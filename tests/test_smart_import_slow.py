"""A slow vepathos-smart-import does not take the rest of the API with it: while more requests than the pool and the
shared threads can hold wait for it, they hold no connection and another route answers."""
import os
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("RDBMS_URL", "sqlite://")

import anyio
import httpx
from sqlmodel import Session

import main
from models.smart_import_job import SmartImportJob
from routes import smart_imports
from tests import test_bks_slow_service as slow

BASE = "/imports/smart"
READS = [f"{BASE}/health", f"{BASE}/coverage?lat=1&lon=1", f"{BASE}/imp_1", f"{BASE}/imp_1/preview",
         f"{BASE}/imp_1/progress", f"{BASE}/imp_1/issues", f"{BASE}/imp_1/download"]
REQUESTS = main.THREADPOOL_LIMIT + slow.POOL_SIZE + 3


class SlowImports(slow.SlowService):
    """Smart-import behind a transport, sync or async. While ``answering`` is clear, calls wait in it."""

    def __call__(self, request):
        super().__call__(request)
        return self._answer(request)

    async def wait_async(self, request):
        self.waiting += 1
        while not self.answering.is_set():
            await anyio.sleep(0.01)
        self.waiting -= 1
        return self._answer(request)

    @staticmethod
    def _answer(request):
        job = "imp_new" if request.method == "POST" and request.url.path == "/imports" else "imp_1"
        return httpx.Response(200, json={"job_id": job, "status": "ready"})


class TestSlowSmartImport(slow.SlowServiceCase):
    def setUp(self):
        super().setUp()
        with Session(self.engine) as db:
            db.add(SmartImportJob(job_id="imp_1", company_id=1, filename="x.csv"))
            db.add(SmartImportJob(job_id="imp_other", company_id=2, filename="x.csv"))
            db.commit()
        self.service = SlowImports()
        self.addCleanup(self.service.answering.set)
        fake = SimpleNamespace(
            RequestError=httpx.RequestError,
            Client=partial(httpx.Client, transport=httpx.MockTransport(self.service)),
            AsyncClient=partial(httpx.AsyncClient, transport=httpx.MockTransport(self.service.wait_async)))
        for name, value in (("httpx", fake), ("SMART_IMPORT_ENABLED", True)):
            patcher = patch.object(smart_imports, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _job(self, job_id):
        with Session(self.engine) as db:
            return db.get(SmartImportJob, job_id)

    def _answers(self, method, path, requests, in_service, **options):
        answers = self._another_route_answers_while_waiting(method, path, requests, in_service, **options)
        return {r.status_code for r in answers}

    def test_reads_leave_the_rest_of_the_api_working(self):
        for path in READS:
            with self.subTest(path):
                self.assertEqual(self._answers("GET", path, REQUESTS, smart_imports.READ_THREADS.total_tokens), {200})

    def test_mapping_and_geocode_too(self):
        for method, path, status in (("PUT", "mapping", 200), ("POST", "geocode", 202)):
            with self.subTest(path):
                self.assertEqual(self._answers(method, f"{BASE}/imp_1/{path}", REQUESTS,
                                               smart_imports.WORK_THREADS.total_tokens), {status})

    def test_uploads_too_and_the_job_is_still_recorded(self):
        # An upload waits in the event loop, without a thread: all of them reach the service.
        self.assertEqual(self._answers("POST", BASE, 10, 10, files={"file": ("x.csv", b"a,b\n1,2\n")}, json=None), {201})
        self.assertEqual(self._job("imp_new").company_id, 1)

    def test_a_delete_drops_the_row_after_the_service_confirms(self):
        self.assertEqual(self._answers("DELETE", f"{BASE}/imp_1", 1, 1), {204})
        self.assertIsNone(self._job("imp_1"))

    def test_another_companys_job_never_reaches_the_service(self):
        self.assertEqual(self._call("GET", f"{BASE}/imp_other").status_code, 404)
        self.assertEqual(self._call("DELETE", f"{BASE}/imp_other").status_code, 404)
        self.assertIsNotNone(self._job("imp_other"))


if __name__ == "__main__":
    unittest.main()
