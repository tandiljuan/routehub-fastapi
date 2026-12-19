"""BKS optimizations of a lot: improve the lot's current plan with vepathos-bks-optimizer.

The lot's plan request (the same one the engine receives) goes to the service with the lot's current plan as the
starting solution. The service searches in the background and keeps the solution cards; RouteHub stores only the
authorization record (BksOptimization) and reads state, cards and routes from the service.

Picking a solution creates a new plan for the lot (origin "bks") with the solution's routes, stored the same way
as an engine result; it becomes the lot's latest plan. The lot stays editable while an optimization runs: if the
plan request built today differs from the one sent, the optimization is stale and its solutions cannot be picked.

The service can be slow or gone (it runs on another machine, behind a tunnel), and that must not stop the rest of
the API. So a route never waits for it with a pooled database connection in hand: it reads what it needs, returns
the connection (``_release``) and then calls. And it waits in threads of its own (``_route``), not in the
ones every other route shares.

With BKS_OPTIMIZER_ENABLED=false (default) every route answers 404.
"""
from __future__ import annotations

import hashlib
import json
import logging
from functools import partial, wraps
from typing import Any

import anyio
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlmodel import select

import libs.bks_optimizer as bks
from libs.bks_optimizer import BksOptimizerError
from libs.lot_persistence import (
    fetch_lot_delivery_rows,
    load_delivery_lot_for_plan,
    load_delivery_plan_detail,
    persist_processing_plan_routes,
    vehicle_ids_by_wire_type as _vehicle_ids,
)
from libs.lot_plan_adapter import _FleetLinkStub, _stub_vehicle
from libs.package_wire import build_package_id_to_delivery_id_map
from libs.plan_wire import wire_request
from libs.tenant.context import CompanyDep, assert_company_match
from models.bks_optimization import BksOptimization
from models.database import Session as DbSession
from models.delivery_plan import DeliveryPlan
from models.enum import DeliveryLotState
from models.lot_config import LotConfig
from routes.delivery_lots import _dump_plan_or_500, build_lot_plan_context

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/lots", tags=["bks-optimizations"])

BUSY = (DeliveryLotState.PROCESSING, DeliveryLotState.OPTIMIZING)
# The idempotency key comes from the lot, its plan and the options, so a second click while a search is queued or
# running returns that search. Once it has finished, the same options start a new one: the key takes a suffix
# (-r1, -r2, …) until it names an optimization that does not exist yet or is still running.
FINISHED = {"completed", "failed", "cancelled"}
MAX_RERUNS = 100
# Threads that may wait for the service at once, per process. Apart from main.THREADPOOL_LIMIT, which serves every
# other route; writes have their own, so a client that insists on reading cannot hold back one that applies a
# solution. Further requests queue without a thread or a database connection.
READ_THREADS = anyio.CapacityLimiter(8)
WRITE_THREADS = anyio.CapacityLimiter(3)
# Giving a connection back never queues behind requests that are waiting for one.
RELEASE_THREADS = anyio.CapacityLimiter(2)


def _route(method: str, path: str, threads: anyio.CapacityLimiter, **options):
    """``router.get``/``router.post`` for a sync route that waits for the service: it runs in ``threads``."""
    def decorate(fn):
        @wraps(fn)
        async def run(**kwargs):
            # The authorization already took a connection: give it back before queueing for a thread.
            await anyio.to_thread.run_sync(_release, kwargs["db"], limiter=RELEASE_THREADS)
            return await anyio.to_thread.run_sync(partial(fn, **kwargs), limiter=threads)
        router.add_api_route(path, run, methods=[method], **options)
        return fn
    return decorate


def _release(db) -> None:
    """Return the session's connection to the pool. The session can be used again: it takes a connection on its next
    query, and that transaction starts scoped to the same company (libs/rls.py keeps it in ``session.info``). Rows
    read before are detached: take plain values from them first, and read again whatever is needed afterwards.
    Anything not committed is dropped."""
    db.close()


class BksOptimizationCreate(BaseModel):
    """What the caller may choose; everything else comes from the lot."""

    options: dict[str, Any] | None = Field(
        default=None,
        description="vepathos-bks-optimizer options (recipe, objective, effort, stop, solutions); the fleet is "
                    "not an option, it comes from the lot's plan; the service validates them",
    )
    label: str | None = Field(default=None, max_length=120)


def _client():
    client = bks.client()
    if client is None:
        raise HTTPException(status_code=404, detail="BKS optimization is disabled. Set BKS_OPTIMIZER_ENABLED=true.")
    return client


def _upstream_error(exc: BksOptimizerError) -> HTTPException:
    """The service's error with the same meaning: its 4xx as-is, anything else as 502."""
    status = exc.status if exc.status and 400 <= exc.status < 500 else 502
    headers = {"Retry-After": exc.retry_after} if exc.retry_after else None
    return HTTPException(status_code=status, headers=headers,
                         detail={"code": exc.code or "bks_optimizer_unavailable", "message": str(exc),
                                 "details": exc.details})


def _lot(db, lot_id: int, company_id: int):
    lot_db = load_delivery_lot_for_plan(db, lot_id)
    assert_company_match(lot_db, company_id, "Delivery lot")
    return lot_db


def _record(db, lot_db, optimization_id: str) -> BksOptimization:
    row = db.get(BksOptimization, optimization_id)
    if row is None or row.delivery_lot_id != lot_db.id or row.company_id != lot_db.company_id:
        raise HTTPException(status_code=404, detail="BKS optimization not found")
    return row


def _request(db, lot_db) -> tuple[dict, str]:
    """The plan request of the lot's latest plan (engine wire format, as it was sent) and its hash.

    A plan from before requests were stored gets one built from the lot now: with the lot's fleet, or, when the
    run-only fleet is gone, with the vehicles its routes used."""
    latest = lot_db.plans[-1] if lot_db.plans else None
    if latest is not None and latest.request_data:
        payload = latest.request_data
    else:
        links = None if lot_db.fleet is not None else _fleet_from_routes(lot_db, latest)
        plan, _ = build_lot_plan_context(db, lot_db, links)
        payload = wire_request(plan)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    return payload, digest


def _keep_request(db, plan_id: int, payload: dict) -> None:
    """Store a rebuilt request on its plan, so the optimization and its later checks compare against the same one.
    The caller commits."""
    plan_db = db.get(DeliveryPlan, plan_id)
    if plan_db is not None and not plan_db.request_data:
        plan_db.request_data = payload
        db.add(plan_db)


def _fleet_from_routes(lot_db, plan_db: DeliveryPlan | None) -> list[_FleetLinkStub]:
    """A stand-in fleet for a lot whose run-only fleet was deleted: one vehicle per route of its latest plan, typed
    as the plan named it. A type the lot's configuration overrides keeps that spelling, so its rules apply."""
    if plan_db is None or not plan_db.paths:
        raise HTTPException(status_code=409, detail={
            "code": "lot_request_unavailable",
            "message": "The lot has no fleet and no routes to rebuild it from: plan it again first"})
    config = lot_db.config_data or LotConfig()
    overrides = {o.vehicle_id.lower(): o.vehicle_id
                 for o in (config.vehicles.overrides if config.vehicles and config.vehicles.overrides else [])}
    fleet: dict[str, _FleetLinkStub] = {}
    for path in plan_db.paths:
        typed = str((path.route_data or {}).get("vehicle_type") or "")
        vehicle = path.vehicle
        if not typed and vehicle is None:
            raise HTTPException(status_code=409, detail={
                "code": "lot_request_unavailable",
                "message": "A route of the lot's plan has no vehicle: plan the lot again first"})
        name = getattr(vehicle, "name", None) if vehicle is not None else None
        wire = overrides.get(typed.lower()) or (name if name and name.lower() == typed.lower() else None) \
            or name or typed
        link = fleet.get(wire.lower())
        if link is None:
            fleet[wire.lower()] = _FleetLinkStub(
                1, vehicle if vehicle is not None else _stub_vehicle(wire), wire_type=wire,
                catalog_vehicle_id=str(vehicle.id) if vehicle is not None else None)
        else:
            link.quantity += 1
    return list(fleet.values())


def _current_plan(lot_db) -> DeliveryPlan | None:
    """The lot's latest plan, when it has routes to improve."""
    if lot_db.state != DeliveryLotState.PROCESSED or not lot_db.plans:
        return None
    plan_db = lot_db.plans[-1]
    return plan_db if plan_db.paths else None


def baseline_routes(plan_db: DeliveryPlan, vehicle_types: list[str]) -> list[dict]:
    """The plan's routes as the service's starting solution: vehicle type and package ids in visit order. The type
    is written as the plan request names it (``vehicle_types``): the engine may echo it in another case."""
    names = {str(t).lower(): str(t) for t in vehicle_types}
    routes = []
    for path in sorted(plan_db.paths, key=lambda p: (p.route_data or {}).get("route_index", 0)):
        data = path.route_data or {}
        package_ids = [str(pkg["package_id"]) for wp in data.get("optimized_waypoints") or []
                       for pkg in wp.get("packages") or [] if pkg.get("package_id") is not None]
        if not package_ids:
            continue
        # A route re-sequenced in place ("start at this stop") keeps its vehicle but not the type the engine echoed.
        typed = data.get("vehicle_type") or (getattr(path.vehicle, "name", None) if path.vehicle is not None else None)
        if not typed:
            raise HTTPException(status_code=422, detail={
                "code": "plan_without_vehicle_types",
                "message": "The current plan does not record its vehicle types; plan the lot again before optimizing it"})
        vtype = str(typed)
        route = {"vehicle_type": names.get(vtype.lower(), vtype), "package_ids": package_ids}
        # The rule the optimizer routed it by, so the service measures the plan with the same one. Plans stored
        # before the optimizer reported it carry none: the service then goes by the plan request.
        if data.get("weight_routes") in ("length", "travel_time"):
            route["weight_routes"] = data["weight_routes"]
        routes.append(route)
    return routes


def _links(row: BksOptimization) -> dict:
    """What RouteHub adds to the service's answer, as plain values: they outlive the session's connection."""
    return {"lot_id": row.delivery_lot_id, "base_plan_id": row.base_plan_id, "result_plan_id": row.result_plan_id}


def _with_lot(item: dict, links: dict, stale: bool | None = None) -> dict:
    out = dict(item, **links)
    if stale is not None:
        out["stale"] = stale
    return out


def _service_request(db, lot_db, body: BksOptimizationCreate):
    """The service's request for the lot (its plan request, the current plan as baseline, the caller's options),
    the lot's current plan and the request's hash. Raises 409/422 when the lot cannot be optimized now."""
    if lot_db.state in BUSY:
        raise HTTPException(status_code=409, detail={"code": "lot_busy",
                                                     "message": "The lot is being planned; wait until it finishes"})
    plan_db = _current_plan(lot_db)
    if plan_db is None:
        raise HTTPException(status_code=409, detail={"code": "lot_not_planned",
                                                     "message": "The lot has no plan to improve; plan it first"})
    payload, digest = _request(db, lot_db)
    options = dict(body.options or {}, **({"label": body.label} if body.label else {}))
    ref = {"lot_id": str(lot_db.id), "plan_id": str(plan_db.id)}
    if lot_db.milestone is not None and lot_db.milestone.name:  # the service files the run under the lot's depot
        ref["depot"] = lot_db.milestone.name
    if payload.get("date"):
        ref["day"] = str(payload["date"])[:10]
    request = {"external_ref": ref, "request": payload,
               "baseline": {"source": "plan", "routes": baseline_routes(
                   plan_db, [v.get("type") for v in payload.get("vehicles") or [] if v.get("type")])},
               "options": options}
    return request, plan_db, digest


def _selectable(db, lot_id: int, company_id: int, optimization_id: str):
    """The lot and the optimization's record, when its solutions can be applied to the lot as it is now (else 409)."""
    lot_db = _lot(db, lot_id, company_id)
    row = _record(db, lot_db, optimization_id)
    if lot_db.state in BUSY:
        raise HTTPException(status_code=409, detail={"code": "lot_busy",
                                                     "message": "The lot is being planned; wait until it finishes"})
    if _request(db, lot_db)[1] != row.context_hash:
        raise HTTPException(status_code=409, detail={
            "code": "lot_changed",
            "message": "The lot changed after this optimization was requested; its solutions no longer apply"})
    return lot_db, row


def _blocking(detail) -> dict:
    """An HTTPException detail as the service's error body."""
    if isinstance(detail, dict) and detail.get("code"):
        return {"code": detail["code"], "message": detail.get("message") or "", "details": detail.get("details")}
    return {"code": "lot_not_optimizable", "message": str(detail), "details": None}


@_route("POST", "/{id}/bks-optimizations/preflight", READ_THREADS,
        summary="Check whether the lot's plan can be optimized (BKS)")
def bks_optimizations_preflight(id: int, body: BksOptimizationCreate, db: DbSession, company_id: CompanyDep):
    """The same checks as starting one, without starting it. Always 200 for a lot of the caller: ``ok`` false with
    ``blocking`` (code, message) when the lot or the service would refuse it."""
    client = _client()
    lot_db = _lot(db, id, company_id)
    try:
        request, _, _ = _service_request(db, lot_db, body)
        _release(db)
        return client.preflight(company_id, request)
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise
        return {"ok": False, "blocking": [_blocking(exc.detail)]}
    except BksOptimizerError as exc:
        if not exc.status or not 400 <= exc.status < 500 or exc.status == 429:
            raise _upstream_error(exc) from exc
        return {"ok": False, "blocking": [{"code": exc.code or "bks_optimizer_refused", "message": str(exc),
                                           "details": exc.details}]}


@_route("POST", "/{id}/bks-optimizations", WRITE_THREADS, status_code=202, summary="Optimize the lot's plan (BKS)")
def bks_optimizations_post(id: int, body: BksOptimizationCreate, db: DbSession, company_id: CompanyDep):
    client = _client()
    lot_db = _lot(db, id, company_id)
    request, plan_db, digest = _service_request(db, lot_db, body)
    lot_id, plan_id = lot_db.id, plan_db.id
    _release(db)
    options = request["options"]
    base = "lot-{}-plan-{}-{}".format(lot_id, plan_id, hashlib.sha256(
        (digest + json.dumps(options, sort_keys=True)).encode()).hexdigest()[:24])
    try:
        for rerun in range(MAX_RERUNS):
            key = base if rerun == 0 else f"{base}-r{rerun}"
            accepted = client.submit(company_id, request, key)
            known = db.get(BksOptimization, accepted["optimization_id"]) is not None
            _release(db)
            if not known or client.get(company_id, accepted["optimization_id"]).get("status") not in FINISHED:
                break
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc
    _keep_request(db, plan_id, request["request"])
    row = db.get(BksOptimization, accepted["optimization_id"])
    if row is None:
        row = BksOptimization(optimization_id=accepted["optimization_id"], company_id=company_id,
                              delivery_lot_id=lot_id, base_plan_id=plan_id, context_hash=digest, label=body.label)
        db.add(row)
    db.commit()  # the record, and the plan's rebuilt request
    logger.info("lot.bks.queue company=%s lot=%s plan=%s optimization=%s", company_id, id, plan_id,
                row.optimization_id)
    return _with_lot(accepted, _links(row))


@_route("GET", "/{id}/bks-optimizations", READ_THREADS, summary="List the lot's BKS optimizations")
def bks_optimizations_list(id: int, db: DbSession, company_id: CompanyDep):
    client = _client()
    lot_db = _lot(db, id, company_id)
    lot_id = lot_db.id
    links = {r.optimization_id: _links(r) for r in db.exec(
        select(BksOptimization).where(BksOptimization.delivery_lot_id == lot_id)).all()}
    _release(db)
    try:
        items = client.list(company_id, lot_id=str(lot_id))
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc
    return {"items": [_with_lot(i, links[i["optimization_id"]]) for i in items if i["optimization_id"] in links]}


@_route("GET", "/{id}/bks-optimizations/{optimization_id}", READ_THREADS, summary="Get a BKS optimization of the lot")
def bks_optimizations_get(id: int, optimization_id: str, db: DbSession, company_id: CompanyDep):
    client = _client()
    lot_db = _lot(db, id, company_id)
    row = _record(db, lot_db, optimization_id)
    links, stale = _links(row), _request(db, lot_db)[1] != row.context_hash
    _release(db)
    try:
        item = client.get(company_id, optimization_id)
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc
    return _with_lot(item, links, stale=stale)


@_route("POST", "/{id}/bks-optimizations/{optimization_id}/cancel", WRITE_THREADS,
        summary="Cancel a BKS optimization")
def bks_optimizations_cancel(id: int, optimization_id: str, db: DbSession, company_id: CompanyDep):
    client = _client()
    links = _links(_record(db, _lot(db, id, company_id), optimization_id))
    _release(db)
    try:
        return _with_lot(client.cancel(company_id, optimization_id), links)
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc


@_route("GET", "/{id}/bks-optimizations/{optimization_id}/solutions", READ_THREADS,
        summary="The optimization's solution cards")
def bks_optimizations_solutions(id: int, optimization_id: str, request: Request, db: DbSession,
                                company_id: CompanyDep):
    """Query parameters (valid, kind, sort, order, max, keep, …) are passed to the service as-is."""
    client = _client()
    _record(db, _lot(db, id, company_id), optimization_id)
    _release(db)
    try:
        return client.solutions(company_id, optimization_id, dict(request.query_params))
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc


@_route("GET", "/{id}/bks-optimizations/{optimization_id}/solutions/{solution_id}", READ_THREADS,
        summary="One solution card")
def bks_optimizations_solution(id: int, optimization_id: str, solution_id: str, db: DbSession,
                               company_id: CompanyDep):
    client = _client()
    _record(db, _lot(db, id, company_id), optimization_id)
    _release(db)
    try:
        return client.solution(company_id, optimization_id, solution_id)
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc


@_route("GET", "/{id}/bks-optimizations/{optimization_id}/solutions/{solution_id}/routes", READ_THREADS,
        summary="One solution's routes, without applying it")
def bks_optimizations_solution_routes(id: int, optimization_id: str, solution_id: str, db: DbSession,
                                      company_id: CompanyDep):
    """The solution's routes in the engine's format (stops in order, drawn line, km and duration per route), so the
    web can show or export it side by side with the lot's plan. Read-only: the lot and its plans stay as they are."""
    client = _client()
    _record(db, _lot(db, id, company_id), optimization_id)
    _release(db)
    try:
        return client.routes(company_id, optimization_id, solution_id).model_dump(exclude_none=True)
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc


@_route("GET", "/{id}/bks-optimizations/{optimization_id}/solutions/{solution_id}/plan", READ_THREADS,
        summary="One solution as a plan (like GET /plan), without applying it", response_model=None)
def bks_optimizations_solution_plan(id: int, optimization_id: str, solution_id: str, db: DbSession,
                                    company_id: CompanyDep):
    """The solution shaped like the lot's plan — deliveries, addresses, arrival times — so the web exports it (PDF,
    Excel, CSV, maps) like the plan on screen. It is built exactly as applying it would, inside a transaction that
    is rolled back: nothing is stored, the lot and its plans stay as they are, and the service is not told it was
    picked."""
    client = _client()
    _record(db, _lot(db, id, company_id), optimization_id)
    _release(db)
    try:
        result = client.routes(company_id, optimization_id, solution_id)
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc
    lot_db = _lot(db, id, company_id)
    base_request = lot_db.plans[-1].request_data if lot_db.plans else None
    plan_db = DeliveryPlan(delivery_lot_id=lot_db.id, optimizer_id=f"{optimization_id}:{solution_id}", origin="bks",
                           request_data=base_request)
    try:
        db.add(plan_db)
        db.flush()
        persist_processing_plan_routes(
            db, plan_db, lot_db.milestone.id, result.routes or [], result=result,
            package_to_delivery=build_package_id_to_delivery_id_map(fetch_lot_delivery_rows(db, lot_db.id)),
            wire_type_to_vehicle=_vehicle_ids(db, lot_db),
        )
        db.flush()
        response = _dump_plan_or_500(load_delivery_plan_detail(db, plan_db.id))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        db.rollback()
    return response


@_route("POST", "/{id}/bks-optimizations/{optimization_id}/solutions/{solution_id}/select", WRITE_THREADS,
        summary="Apply a solution to the lot", response_model=None)
def bks_optimizations_select(id: int, optimization_id: str, solution_id: str, db: DbSession,
                             company_id: CompanyDep):
    """Creates a new plan for the lot (origin "bks") with the solution's routes and returns it like GET /plan."""
    client = _client()
    _selectable(db, id, company_id, optimization_id)
    _release(db)
    try:
        result = client.routes(company_id, optimization_id, solution_id)
    except BksOptimizerError as exc:
        raise _upstream_error(exc) from exc
    # The lot may have changed while the routes came: what is stored goes by the lot as it is now.
    lot_db, row = _selectable(db, id, company_id, optimization_id)
    base_request = lot_db.plans[-1].request_data if lot_db.plans else None
    # The applied solution answers the same request: it keeps it, so the lot can be optimized again from it.
    plan_db = DeliveryPlan(delivery_lot_id=lot_db.id, optimizer_id=f"{optimization_id}:{solution_id}", origin="bks",
                           request_data=base_request)
    db.add(plan_db)
    db.flush()
    try:
        persist_processing_plan_routes(
            db, plan_db, lot_db.milestone.id, result.routes or [], result=result,
            package_to_delivery=build_package_id_to_delivery_id_map(fetch_lot_delivery_rows(db, lot_db.id)),
            wire_type_to_vehicle=_vehicle_ids(db, lot_db),
        )
        # The one call made with the transaction open: the plan is stored only if the service keeps the solution.
        # WRITE_THREADS bounds how many connections this can hold.
        client.select(company_id, optimization_id, solution_id)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BksOptimizerError as exc:
        db.rollback()
        raise _upstream_error(exc) from exc
    lot_db.state = DeliveryLotState.PROCESSED
    row.selected_solution_id, row.result_plan_id = solution_id, plan_db.id
    db.add(lot_db)
    db.add(row)
    db.commit()
    logger.info("lot.bks.select company=%s lot=%s optimization=%s solution=%s plan=%s", company_id, id,
                optimization_id, solution_id, plan_db.id)
    return _dump_plan_or_500(load_delivery_plan_detail(db, plan_db.id))
