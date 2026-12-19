"""A slow vepathos-bks-optimizer does not take the rest of the API with it.

Seen in prod on 2026-12-18: a web client in a loop asked for a lot's optimizations again and again while the service
answered slowly. Each request held a pooled connection for the whole wait, and every route of the API ended in
"QueuePool limit of size 10 overflow 5 reached".

The real app, with a small connection pool and a service that does not answer until the test lets it: more requests
than the pool and the shared threads can hold are left waiting, and another route must still answer.
"""
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

os.environ.setdefault("RDBMS_URL", "sqlite://")

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.pool import QueuePool
from sqlmodel import Session, SQLModel, create_engine

import main
import models.database as database
import routes.bks_optimizations as bks_route
from libs.authorization.authorization import API_KEY_PREFIX, hash_api_key
from libs.bks_optimizer import BksOptimizer
from models.api_key import ApiKey
from models.bks_optimization import BksOptimization
from models.company import Company
from models.delivery import Delivery
from models.delivery_lot import DeliveryLot
from models.delivery_plan import DeliveryPath, DeliveryPlan
from models.enum import DeliveryLotState
from models.milestone import Milestone
from models.tenant import Tenant
from models.vehicle import Vehicle

KEY = f"{API_KEY_PREFIX}slow-service"
HEADERS = {"Authorization": f"Bearer {KEY}"}
OID, SID = "bko_000000000001", "sol_3"
BASE = "/lots/1/bks-optimizations"
REQUEST = {"addresses": [], "vehicles": [{"type": "van"}]}
WAYPOINTS = [{"order": i, "lat": -34.6, "lng": -58.4, "packages": [{"package_id": p}] if p else []}
             for i, p in enumerate([None, "11", "12"])]
POOL_SIZE = 2

READS = [("GET", BASE), ("GET", f"{BASE}/{OID}"), ("GET", f"{BASE}/{OID}/solutions"),
         ("GET", f"{BASE}/{OID}/solutions/{SID}"), ("GET", f"{BASE}/{OID}/solutions/{SID}/routes"),
         ("GET", f"{BASE}/{OID}/solutions/{SID}/plan"), ("POST", f"{BASE}/preflight")]


class SlowService:
    """The service behind an httpx.MockTransport. While ``answering`` is clear, calls wait in it."""

    def __init__(self):
        self.answering, self.lock, self.waiting = threading.Event(), threading.Lock(), 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.waiting += 1
        self.answering.wait(20)
        with self.lock:
            self.waiting -= 1
        path = request.url.path
        if path.endswith("/routes"):
            return httpx.Response(200, json={"status": "completed", "routes": [
                {"route_id": "r1", "vehicle_type": "van", "route_geometry": [[-34.6, -58.4]],
                 "optimized_waypoints": WAYPOINTS, "total_distance_km": 9.5}]})
        if path.endswith("/preflight"):
            return httpx.Response(200, json={"ok": True, "blocking": []})
        if path.endswith("/solutions"):
            return httpx.Response(200, json={"items": [], "total": 0})
        item = {"optimization_id": OID, "status": "running"}
        if path.endswith("/v1/bks-optimizations") and request.method == "GET":
            return httpx.Response(200, json={"items": [item]})
        return httpx.Response(200, json=item)


class SlowServiceCase(unittest.TestCase):
    """The real app on a small pool, with a service that waits. Also the base of test_smart_import_slow.py."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        # A file, not ":memory:": each pooled connection must be a real one of its own.
        self.engine = create_engine(f"sqlite:///{folder.name}/test.db", poolclass=QueuePool, pool_size=POOL_SIZE,
                                    max_overflow=0, pool_timeout=2, connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        SQLModel.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(Tenant(id=1, alias="client-web"))
            db.add(Company(id=1, tenant_id=1, alias="c1"))
            db.add(ApiKey(company_id=1, name="t", key_prefix=KEY[:12], key_hash=hash_api_key(KEY)))
            db.add(Milestone(id=1, name="Depot", location="-34.6,-58.4", company_id=1))
            db.add(Vehicle(id=1, name="van", company_id=1))
            for delivery_id in (11, 12):
                db.add(Delivery(id=delivery_id, destination="-34.6,-58.4", company_id=1, milestone_id=1))
            db.add(DeliveryLot(id=1, company_id=1, milestone_id=1, state=DeliveryLotState.PROCESSED))
            db.add(DeliveryPlan(id=1, delivery_lot_id=1, optimizer_id="sess-1", request_data=REQUEST))
            db.add(DeliveryPath(delivery_plan_id=1, milestone_id=1, route_data={
                "route_index": 0, "vehicle_type": "van", "optimized_waypoints": WAYPOINTS}))
            db.commit()
            digest = bks_route._request(db, db.get(DeliveryLot, 1))[1]
            db.add(BksOptimization(optimization_id=OID, company_id=1, delivery_lot_id=1, base_plan_id=1,
                                   context_hash=digest))
            db.commit()

        for name, value in (("engine", self.engine), ("SESSION_SLOTS", database._session_slots(POOL_SIZE))):
            patcher = patch.object(database, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = SlowService()
        client = BksOptimizer("http://bks", "k", transport=httpx.MockTransport(self.service))
        patcher = patch.object(bks_route.bks, "client", lambda: client)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Entered, so every request runs in one event loop with main.THREADPOOL_LIMIT, like a uvicorn worker.
        self.http = TestClient(main.app, raise_server_exceptions=False)
        self.http.__enter__()
        self.addCleanup(self.http.__exit__, None, None, None)
        self.addCleanup(self.service.answering.set)  # a failed test leaves nobody waiting

    def _wait_for(self, condition, what):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.01)

    def _call(self, method, path, **options):
        options.setdefault("json", None if method == "GET" else {})
        return self.http.request(method, path, headers=HEADERS, **options)

    def _another_route_answers_while_waiting(self, method, path, requests, in_service, **options):
        self.service.answering.clear()
        with ThreadPoolExecutor(requests) as clients:
            slow = [clients.submit(self._call, method, path, **options) for _ in range(requests)]
            try:
                self._wait_for(lambda: self.service.waiting == in_service, "the requests never reached the service")
                self._wait_for(lambda: self.engine.pool.checkedout() == 0, "a waiting request holds a connection")
                started = time.monotonic()
                other = self._call("GET", "/vehicles")
                self.assertEqual(other.status_code, 200, other.text)
                self.assertLess(time.monotonic() - started, 1)
                self.assertEqual(self.service.waiting, in_service)  # they were still waiting
            finally:
                self.service.answering.set()
            return [f.result(timeout=20) for f in slow]


class TestSlowService(SlowServiceCase):
    def test_reads_leave_the_rest_of_the_api_working(self):
        threads = int(bks_route.READ_THREADS.total_tokens)
        requests = main.THREADPOOL_LIMIT + POOL_SIZE + 3  # more than the shared threads and the pool together
        for method, path in READS:
            with self.subTest(f"{method} {path}"):
                answers = self._another_route_answers_while_waiting(method, path, requests, threads)
                self.assertEqual({r.status_code for r in answers}, {200}, answers[0].text)

    def test_the_answers_still_carry_the_lots_data(self):
        self.service.answering.set()
        links = {"lot_id": 1, "base_plan_id": 1, "result_plan_id": None}
        item, = self._call("GET", BASE).json()["items"]
        self.assertEqual(item, {"optimization_id": OID, "status": "running", **links})
        self.assertEqual(self._call("GET", f"{BASE}/{OID}").json(),
                         {"optimization_id": OID, "status": "running", "stale": False, **links})
        plan = self._call("GET", f"{BASE}/{OID}/solutions/{SID}/plan").json()
        self.assertEqual([[str(d) for d in wp["delivery_ids"]] for wp in plan["delivery_paths"][0]["optimized_waypoints"]
                          if wp.get("delivery_ids")], [["11"], ["12"]])

    def test_writes_wait_without_a_connection_too(self):
        # Applying a solution waits first for its routes; only recording the pick runs with the transaction open.
        for path in (BASE, f"{BASE}/{OID}/cancel", f"{BASE}/{OID}/solutions/{SID}/select"):
            with self.subTest(path):
                answer, = self._another_route_answers_while_waiting("POST", path, 1, 1)
                self.assertIn(answer.status_code, (200, 202), answer.text)

    def test_waiting_reads_do_not_hold_back_a_write(self):
        with ThreadPoolExecutor(20) as clients:
            slow = [clients.submit(self._call, "GET", BASE) for _ in range(15)]
            threads = int(bks_route.READ_THREADS.total_tokens)
            try:
                self._wait_for(lambda: self.service.waiting == threads, "the reads never reached the service")
                write = clients.submit(self._call, "POST", f"{BASE}/{OID}/cancel")
                self._wait_for(lambda: self.service.waiting == threads + 1, "the write is queued behind the reads")
            finally:
                self.service.answering.set()
            self.assertEqual({f.result(timeout=20).status_code for f in [*slow, write]}, {200})

    def test_a_lot_that_changes_while_its_routes_come_is_not_overwritten(self):
        with ThreadPoolExecutor(1) as clients:
            pick = clients.submit(self._call, "POST", f"{BASE}/{OID}/solutions/{SID}/select")
            try:
                self._wait_for(lambda: self.service.waiting == 1, "the request never reached the service")
                with Session(self.engine) as db:  # planned again meanwhile
                    db.add(DeliveryPlan(id=2, delivery_lot_id=1, optimizer_id="sess-2",
                                        request_data=dict(REQUEST, date="2026-12-19")))
                    db.commit()
            finally:
                self.service.answering.set()
            answer = pick.result(timeout=20)
        self.assertEqual((answer.status_code, answer.json()["message"]["code"]), (409, "lot_changed"))


class TestReadTimeout(unittest.TestCase):
    def test_small_reads_wait_less_than_the_calls_that_carry_a_plan(self):
        seen = {}

        def handler(request):
            seen[request.method, request.url.path.rsplit("/", 1)[-1]] = request.extensions["timeout"]["read"]
            return httpx.Response(200, json={"items": [], "status": "completed", "routes": []})

        client = BksOptimizer("http://bks", "k", 90, httpx.MockTransport(handler), read_timeout=15)
        client.list(1), client.get(1, "bko_1"), client.solutions(1, "bko_1"), client.solution(1, "bko_1", "sol_1")
        self.assertEqual(set(seen.values()), {15})
        seen.clear()
        client.routes(1, "bko_1", "sol_1"), client.preflight(1, {}), client.submit(1, {}, "k")
        client.select(1, "bko_1", "sol_1"), client.cancel(1, "bko_1")
        self.assertEqual(set(seen.values()), {90})
        self.assertEqual(BksOptimizer("http://bks", "k", 10, read_timeout=15).read_timeout, 10)  # never above it


if __name__ == "__main__":
    unittest.main()
