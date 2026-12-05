"""The dashboard's routes: the page at ``/dev`` and its JSON API under ``/dev/api``."""
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.requests import HTTPConnection

from .activity import describe_exceptions, describe_logs, describe_mail, describe_queries
from .cache_info import describe_cache
from .channels import describe_broadcasts
from .introspect import describe_database, describe_models, describe_routes
from .queue_info import describe_queue
from .schedule_info import describe_schedule
from .settings import PATH
from .store import broadcasts, cache_ops, exceptions, mails, store

_LOCAL = frozenset({"127.0.0.1", "::1", "localhost"})

#: The page shows data it did not write (headers, bodies, SQL, log lines), so it may run only its own
#: inline script and talk only to its own origin.
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _hostname(host_header: str) -> str:
    """``localhost:8000`` -> ``localhost``, ``[::1]:8000`` -> ``::1``."""
    if host_header.startswith("["):
        return host_header[1:host_header.find("]")]
    return host_header.split(":", 1)[0]


def _local_only(request: HTTPConnection) -> None:
    """Answer 404 unless the caller is on this machine **and** addressed it as localhost.

    The second check is against DNS rebinding: a page on another site can make the browser send
    requests to 127.0.0.1, but with that site's name in the ``Host`` header.
    """
    client = request.client.host if request.client else None
    if client not in _LOCAL or _hostname(request.headers.get("host", "")).lower() not in _LOCAL:
        raise HTTPException(status_code=404)


def _json(data: Any) -> JSONResponse:
    return JSONResponse(jsonable_encoder(data), headers=_HEADERS)


def _page() -> str:
    return (Path(__file__).with_name("page.html")).read_text(encoding="utf-8")


def build_router() -> APIRouter:
    router = APIRouter(prefix=PATH, include_in_schema=False, dependencies=[Depends(_local_only)])

    @router.get("")
    async def page() -> HTMLResponse:
        return HTMLResponse(_page(), headers=_HEADERS)

    @router.get("/api/requests")
    async def requests() -> JSONResponse:
        return _json([e.summary() for e in store.all()])

    @router.get("/api/requests/{entry_id}")
    async def request_detail(entry_id: str) -> JSONResponse:
        entry = store.get(entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Request not found.")
        return _json(entry.detail())

    @router.delete("/api/requests")
    async def clear() -> JSONResponse:
        store.clear()
        return _json({"cleared": True})

    @router.get("/api/queries")
    async def queries() -> JSONResponse:
        return _json(describe_queries())

    @router.get("/api/logs")
    async def logs() -> JSONResponse:
        return _json(describe_logs())

    @router.get("/api/exceptions")
    async def exception_list() -> JSONResponse:
        return _json(describe_exceptions())

    @router.delete("/api/exceptions")
    async def clear_exceptions() -> JSONResponse:
        exceptions.clear()
        return _json({"cleared": True})

    @router.get("/api/mail")
    async def mail_list() -> JSONResponse:
        return _json(describe_mail())

    @router.delete("/api/mail")
    async def clear_mail() -> JSONResponse:
        mails.clear()
        return _json({"cleared": True})

    @router.get("/api/routes")
    async def routes(request: Request) -> JSONResponse:
        return _json(describe_routes(request.app, store.all()))

    @router.get("/api/models")
    async def models() -> JSONResponse:
        return _json(describe_models())

    @router.get("/api/broadcasts")
    async def broadcast_events() -> JSONResponse:
        return _json(describe_broadcasts())

    @router.delete("/api/broadcasts")
    async def clear_broadcasts() -> JSONResponse:
        broadcasts.clear()
        return _json({"cleared": True})

    @router.get("/api/schedule")
    async def schedule() -> JSONResponse:
        return _json(await describe_schedule())

    @router.get("/api/queue")
    async def queue() -> JSONResponse:
        return _json(await describe_queue())

    @router.get("/api/cache")
    async def cache() -> JSONResponse:
        return _json(await describe_cache())

    @router.delete("/api/cache")
    async def clear_cache_log() -> JSONResponse:
        cache_ops.clear()
        return _json({"cleared": True})

    @router.get("/api/database")
    async def database() -> JSONResponse:
        return _json(describe_database())

    @router.get("/api/models/{app_label}/{name}/count")
    async def model_count(app_label: str, name: str) -> JSONResponse:
        """``SELECT COUNT(*)`` for one of the loaded models.  Only on request: the page never counts by itself."""
        from tortoise import Tortoise

        model = next((m for label, models in Tortoise.apps.items() if label == app_label
                      for model_name, m in models.items() if model_name == name), None)
        if model is None:
            raise HTTPException(status_code=404, detail="Model not found.")
        try:
            return _json({"count": await model.all().count(), "error": None})
        except Exception as exc:        # e.g. the table does not exist yet: say so instead of a bare 500
            return _json({"count": None, "error": f"{type(exc).__name__}: {exc}"[:200]})

    return router
