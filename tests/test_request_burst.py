"""More requests at once than the connection pool holds: they wait for their turn and all of them are answered.

Each request keeps its connection from the authorization until its response is validated, and needs a shared thread
for every step. Before the turns (models.database.SESSION_SLOTS), 100 requests at once to a fast route locked each
other out until the pool's timeout, and 39 of them answered 500.
"""
import os
import tempfile
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

os.environ.setdefault("RDBMS_URL", "sqlite://")

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.pool import QueuePool
from sqlmodel import Session, SQLModel, create_engine

import main
import models.database as database
from libs.authorization.authorization import API_KEY_PREFIX, hash_api_key
from models.api_key import ApiKey
from models.company import Company
from models.tenant import Tenant
from models.vehicle import Vehicle

KEY = f"{API_KEY_PREFIX}burst"
HEADERS = {"Authorization": f"Bearer {KEY}"}


class TestBurst(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.engine = create_engine(f"sqlite:///{folder.name}/test.db", poolclass=QueuePool, pool_size=10,
                                    max_overflow=5, pool_timeout=3, connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        SQLModel.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(Tenant(id=1, alias="client-web"))
            db.add(Company(id=1, tenant_id=1, alias="c1"))
            db.add(ApiKey(company_id=1, name="t", key_prefix=KEY[:12], key_hash=hash_api_key(KEY)))
            db.add(Vehicle(id=1, name="van", company_id=1))
            db.commit()
        # A query takes a few milliseconds, as over a network.
        event.listen(self.engine, "before_cursor_execute", lambda *_: time.sleep(0.003))
        self.slots = database._session_slots(15)
        self.free = self.slots.value
        for name, value in (("engine", self.engine), ("SESSION_SLOTS", self.slots)):
            patcher = patch.object(database, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.http = TestClient(main.app, raise_server_exceptions=False)
        self.http.__enter__()
        self.addCleanup(self.http.__exit__, None, None, None)

    def _burst(self, path, requests, headers=HEADERS):
        with ThreadPoolExecutor(requests) as clients:
            answers = list(clients.map(lambda _: self.http.get(path, headers=headers).status_code, range(requests)))
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(self.slots.value, self.free)  # every turn came back
        return Counter(answers)

    def test_every_request_of_a_burst_is_answered(self):
        self.assertEqual(self._burst("/vehicles", 150), {200: 150})

    def test_refused_requests_give_their_turn_back(self):
        self.assertEqual(self._burst("/vehicles", 40, headers={}), {401: 40})
        self.assertEqual(self._burst("/vehicles/999", 40), {404: 40})


if __name__ == "__main__":
    unittest.main()
