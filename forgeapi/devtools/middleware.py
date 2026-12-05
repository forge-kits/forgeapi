"""Pure ASGI middleware: records each request (what came in, status, time) for the dashboard."""
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any

from starlette.datastructures import Headers
from starlette.routing import Match
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .context import current
from .hooks import install_sql_hook
from .bodies import parse_body
from .settings import PATH
from .store import ExceptionRecord, RequestEntry, exceptions, store

#: Bodies up to this size are read (and handed on unchanged) so the dashboard can show them.
MAX_BODY = 64 * 1024
#: Requests that are not recorded: the dashboard itself and the built-in API docs.
SKIP_PATHS = (PATH, "/docs", "/redoc", "/openapi.json")
_CAPTURED_TYPES = ("application/json", "application/x-www-form-urlencoded")


def _skipped(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in SKIP_PATHS)


def _is_preflight(scope: Scope) -> bool:
    """The CORS preflight: an OPTIONS with Access-Control-Request-Method.  The browser sends it, the app never asked."""
    return scope.get("method") == "OPTIONS" and any(k == b"access-control-request-method" for k, _ in scope.get("headers", []))


def _is_registered(scope: Scope) -> bool:
    """Does the path belong to a route of the app (a controller's, or any other)?  A wrong method counts: it is a 405 to see.

    Whatever no route answers (``/favicon.ico``, ``/robots.txt``, a mistyped URL) is not the app's work and is not
    recorded.  Static file mounts do not count.  When the app cannot be read from the scope, everything is recorded.
    """
    routes = getattr(getattr(scope.get("app"), "router", None), "routes", None)
    if routes is None:
        return True
    for route in routes:
        if isinstance(getattr(route, "app", None), StaticFiles):
            continue
        if route.matches(scope)[0] != Match.NONE:
            return True
    return False


def _wants_body(content_type: str) -> bool:
    kind = content_type.split(";", 1)[0].strip().lower()
    return kind in _CAPTURED_TYPES or kind.endswith("+json")


async def _capture_body(headers: Headers, receive: Receive) -> tuple[Receive, Any]:
    """Read a small JSON or form body for the dashboard and return a ``receive`` that replays it.

    Anything else (large, multipart, streamed, unknown size) is left alone: the stream is not
    touched, so uploads behave exactly as without the dashboard.
    """
    length = headers.get("content-length", "")
    if not length.isdigit() or int(length) == 0:
        return receive, None
    size = int(length)
    content_type = headers.get("content-type", "")
    if size > MAX_BODY or not _wants_body(content_type):
        return receive, f"<{size} bytes, not captured>"

    body = b""
    more = True
    while more:
        message = await receive()
        if message["type"] != "http.request":      # the client went away
            break
        body += message.get("body", b"")
        more = message.get("more_body", False)

    replayed = False

    async def replay() -> Message:
        nonlocal replayed
        if not replayed:
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay, parse_body(body, content_type)


def _exception_record(exc: BaseException, entry: RequestEntry) -> ExceptionRecord:
    frames = traceback.extract_tb(exc.__traceback__)
    mine = [f for f in frames if "site-packages/" not in f.filename.replace("\\", "/")] or list(frames)
    return ExceptionRecord(
        id=uuid.uuid4().hex,
        timestamp=datetime.now(timezone.utc).isoformat(),
        type=type(exc).__name__,
        message=str(exc)[:500],
        location=f"{mine[-1].filename}:{mine[-1].lineno} in {mine[-1].name}" if mine else None,
        traceback="".join(traceback.format_exception(exc))[-8000:],
        request=f"{entry.method} {entry.path}",
        request_id=entry.id,
    )


class DevtoolsMiddleware:
    """Records method, path, status, duration, headers and body of every HTTP request.

    The SQL and log hooks add their lines to the same record through :data:`current`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _skipped(scope.get("path", "")) or _is_preflight(scope) or not _is_registered(scope):
            await self.app(scope, receive, send)
            return

        install_sql_hook()
        headers = Headers(scope=scope)
        client = scope.get("client")
        entry = RequestEntry(
            id=uuid.uuid4().hex,
            method=scope.get("method", "GET"),
            path=scope.get("path", ""),
            query_string=scope.get("query_string", b"").decode("utf-8", errors="replace"),
            client=client[0] if client else None,
            headers=dict(headers),
            payload=None,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        receive, entry.payload = await _capture_body(headers, receive)

        status: int | None = None

        async def capture_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        token = current.set(entry)
        started = time.perf_counter()
        try:
            await self.app(scope, receive, capture_send)
        except Exception as exc:                  # nothing handled it: it becomes a 500
            exceptions.add(_exception_record(exc, entry))
            raise
        finally:
            entry.duration_ms = round((time.perf_counter() - started) * 1000, 3)
            entry.status = status if status is not None else 500     # the app raised before answering
            current.reset(token)
            store.add(entry)
