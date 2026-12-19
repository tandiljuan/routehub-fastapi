"""Routes that wait for another service (vepathos-bks-optimizer, vepathos-smart-import).

Those services can take minutes or be gone, and that must not stop the rest of the API. So a route that calls one
runs in threads of its own, not in the ones every other route shares (main.THREADPOOL_LIMIT), and gives its database
connection back (``release``) before the call.
"""
from __future__ import annotations

import inspect
from functools import partial, wraps

import anyio
from fastapi import APIRouter

from models.database import give_back


def slow_route(router: APIRouter, method: str, path: str, threads: anyio.CapacityLimiter, **options):
    """``router.get``/``router.post``/… for a sync route with a ``db`` parameter: it runs in ``threads``. Further
    requests queue without a thread or a connection. The function itself stays as written."""
    def decorate(fn):
        @wraps(fn)
        async def run(**kwargs):
            # The authorization already took a connection: give it back before queueing for a thread.
            await give_back(kwargs["db"])
            return await anyio.to_thread.run_sync(partial(fn, **kwargs), limiter=threads)
        # FastAPI resolves annotations written as strings in the function's module: here that would be this one.
        run.__signature__ = inspect.signature(fn, eval_str=True)
        router.add_api_route(path, run, methods=[method], **options)
        return fn
    return decorate


def release(db) -> None:
    """Return the session's connection to the pool. The session can be used again: it takes a connection on its next
    query, and that transaction starts scoped to the same company (libs/rls.py keeps it in ``session.info``). Rows
    read before are detached: take plain values from them first, and read again whatever is needed afterwards.
    Anything not committed is dropped."""
    db.close()
