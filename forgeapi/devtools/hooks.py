"""Hooks that feed the dashboard: SQL queries (Tortoise) and log lines of a request, broadcast events."""
import functools
import gc
import inspect
import json
import logging
import os
import sys
import time
import uuid
import weakref
from datetime import datetime, timezone
from types import FrameType
from typing import Any

from contextvars import ContextVar

from .context import current
from .store import BroadcastEvent, CacheOp, Delivery, LogRecord, MailRecord, SqlRecord, broadcasts, cache_ops, mails

_SQL_METHODS = ("execute_query", "execute_insert", "execute_many", "execute_script")
_PATCHED = "_forgeapi_devtools"
#: Frames whose file path contains one of these are not "where the query came from".
_SKIP_IN_PATH = ("site-packages/", ".venv/", "/forgeapi/devtools", "lib/python", "<")
_LOG_SKIP = ("forgeapi.devtools", "forgeapi.access")
#: Frames of these modules are never "where it came from" (by module name: it holds for any install path).
_SKIP_MODULES = ("forgeapi.devtools", "forgeapi.broadcasting", "forgeapi.mail")


# ── SQL ───────────────────────────────────────────────────────────────────────

def _safe(value: Any, depth: int = 0) -> Any:
    """A query parameter as something JSON can carry, cut to a sane size."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= 500 else value[:500] + "..."
    if isinstance(value, (list, tuple)) and depth < 2:
        return [_safe(v, depth + 1) for v in value[:50]]
    return str(value)[:500]


def _caller_location() -> str:
    """``file:line in function`` of the application code that ran the query."""
    frame: FrameType | None = sys._getframe(0)
    cwd = os.getcwd()
    while frame is not None:
        filename = frame.f_code.co_filename
        if (frame.f_globals.get("__name__", "") or "").startswith(_SKIP_MODULES):
            frame = frame.f_back
            continue
        if not any(skip in filename.replace("\\", "/") for skip in _SKIP_IN_PATH):
            shown = os.path.relpath(filename, cwd) if filename.startswith(cwd) else filename
            return f"{shown}:{frame.f_lineno} in {frame.f_code.co_name}"
        frame = frame.f_back
    return "unknown"


def _wrap(original: Any) -> Any:
    @functools.wraps(original)
    async def wrapper(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        entry = current.get()
        if entry is None:
            return await original(self, query, *args, **kwargs)
        location = _caller_location()
        started = time.perf_counter()
        try:
            return await original(self, query, *args, **kwargs)
        finally:
            entry.queries.append(SqlRecord(
                sql=str(query),
                params=_safe(args[0] if args else None),
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
                location=location,
            ))
    setattr(wrapper, _PATCHED, True)
    return wrapper


def _patch(cls: type) -> None:
    for name in _SQL_METHODS:
        method = cls.__dict__.get(name)
        if method is not None and not getattr(method, _PATCHED, False):
            setattr(cls, name, _wrap(method))


def _walk(cls: type) -> None:
    subclasses: list[type] = cls.__subclasses__()
    for sub in subclasses:
        _patch(sub)
        _walk(sub)


def install_sql_hook() -> None:
    """Time every query the database client runs.  Safe to call again: a class is patched once.

    Called on each request rather than at startup, because the backend client class (sqlite,
    postgres, ...) is only imported once Tortoise has been initialised.
    """
    try:
        from tortoise.backends.base.client import BaseDBAsyncClient
    except ImportError:
        return
    _walk(BaseDBAsyncClient)


# ── Logs ──────────────────────────────────────────────────────────────────────

class _EntryLogHandler(logging.Handler):
    """Adds each log record to the request that is running right now."""

    def emit(self, record: logging.LogRecord) -> None:
        entry = current.get()
        if entry is None or record.name.startswith(_LOG_SKIP):
            return
        entry.logs.append(LogRecord(
            level=record.levelname,
            logger=record.name,
            message=self.format(record),
            time=time.strftime("%H:%M:%S", time.localtime(record.created)),
        ))


_log_handler: _EntryLogHandler | None = None


def install_log_hook() -> None:
    """Attach the handler to the root logger (and to ``forgeapi``, which does not propagate to it)."""
    global _log_handler
    if _log_handler is not None:
        return
    _log_handler = _EntryLogHandler(level=logging.DEBUG)
    logging.getLogger().addHandler(_log_handler)
    forge = logging.getLogger("forgeapi")
    if not forge.propagate:
        forge.addHandler(_log_handler)


# ── Broadcasts ────────────────────────────────────────────────────────────────

_MAX_PAYLOAD = 4000         # characters of a payload kept for the dashboard


def _clip(value: Any) -> Any:
    """A payload as the dashboard shows it: very long ones cut."""
    text = json.dumps(value, default=str)
    return value if len(text) <= _MAX_PAYLOAD else text[:_MAX_PAYLOAD] + "..."


def _signature(channel: str, payload: Any) -> str:
    """Channel and payload serialised the way the driver does, so an emit and its delivery match."""
    default: Any
    try:
        from forgeapi.broadcasting.drivers.redis import _json_default as default
    except ImportError:
        default = str
    return channel + "|" + json.dumps(payload, sort_keys=True, default=default)


def _handler_name(handler: Any) -> str:
    return f"{getattr(handler, '__module__', '?')}.{getattr(handler, '__qualname__', repr(handler))}"


def handler_place(handler: Any) -> tuple[str | None, int | None]:
    """``(file, line)`` of a listener function."""
    try:
        original = inspect.unwrap(handler)
        file = inspect.getsourcefile(original)
        return (os.path.relpath(file, os.getcwd()) if file and file.startswith(os.getcwd()) else file,
                inspect.getsourcelines(original)[1])
    except (OSError, TypeError):
        return None, None


_managers: "weakref.WeakSet[Any]" = weakref.WeakSet()


def tracked_managers() -> list[Any]:
    """Every ``BroadcastManager``: the one ``Core`` makes from config and the ones the project makes itself."""
    return list(_managers)


def _namespace(driver: Any) -> str | None:
    return getattr(driver, "_namespace", None)


def _track_managers(manager_class: Any) -> None:
    """Remember new managers, and find the ones that already exist (a project builds its own at import time)."""
    if not getattr(manager_class.__init__, _PATCHED, False):
        original = manager_class.__init__

        @functools.wraps(original)
        def init(self: Any, *args: Any, **kwargs: Any) -> None:
            original(self, *args, **kwargs)
            _managers.add(self)
        setattr(init, _PATCHED, True)
        manager_class.__init__ = init
    for obj in gc.get_objects():                # once, at startup
        if isinstance(obj, manager_class):
            _managers.add(obj)


def _wrap_emit(original: Any) -> Any:
    @functools.wraps(original)
    async def emit(self: Any, channel: str, payload: dict[str, Any]) -> None:
        entry = current.get()
        event = BroadcastEvent(
            id=uuid.uuid4().hex,
            timestamp=datetime.now(timezone.utc).isoformat(),
            channel=channel,
            payload=_clip(payload),
            signature=_signature(channel, payload),
            sender=_caller_location(),
            request=f"{entry.method} {entry.path}" if entry else None,
            namespace=_namespace(getattr(self, "_driver", None)),
        )
        started = time.perf_counter()
        try:
            await original(self, channel, payload)
        except Exception as exc:
            event.emit_error = f"{type(exc).__name__}: {exc}"[:200]
            raise
        finally:
            event.emit_ms = round((time.perf_counter() - started) * 1000, 3)
            broadcasts.add(event)
    setattr(emit, _PATCHED, True)
    return emit


def _wrap_safe_call(original: Any) -> Any:
    @functools.wraps(original)
    async def safe_call(self: Any, handler: Any, data: dict[str, Any]) -> None:
        channel = next((c for c, handlers in self._handlers.items() if handler in handlers), "?")

        @functools.wraps(handler)           # the driver logs handler.__qualname__: keep the listener's own name
        async def traced(payload: dict[str, Any]) -> Any:
            started = time.perf_counter()
            error: str | None = None
            try:
                return await handler(payload)
            except Exception as exc:        # the driver logs it; here it is only noted
                error = f"{type(exc).__name__}: {exc}"[:200]
                raise
            finally:
                file, line = handler_place(handler)
                delivery = Delivery(_handler_name(handler), file, line,
                                    round((time.perf_counter() - started) * 1000, 3), error)
                event = broadcasts.find_sent(channel, _signature(channel, payload), delivery.handler)
                if event is None:           # sent by another process: it only exists here as a delivery
                    event = BroadcastEvent(
                        id=uuid.uuid4().hex, timestamp=datetime.now(timezone.utc).isoformat(), channel=channel,
                        payload=_clip(payload), signature=_signature(channel, payload), sender=None, request=None, local=False,
                        namespace=_namespace(self))
                    broadcasts.add(event)
                event.deliveries.append(delivery)

        await original(self, traced, data)
    setattr(safe_call, _PATCHED, True)
    return safe_call


def install_broadcast_hook() -> None:
    """Record every emit (who, where from, what) and every delivery to a listener (who, how long, failed or not).

    The emit side wraps ``BroadcastManager.emit`` and works for any driver.  The delivery side wraps the Redis
    driver's handler call: another driver is not traced there.
    """
    from forgeapi.broadcasting.manager import BroadcastManager

    _track_managers(BroadcastManager)
    if not getattr(BroadcastManager.emit, _PATCHED, False):
        BroadcastManager.emit = _wrap_emit(BroadcastManager.emit)       # type: ignore[method-assign]
    try:
        from forgeapi.broadcasting.drivers.redis import RedisDriver
    except ImportError:
        return
    if not getattr(RedisDriver._safe_call, _PATCHED, False):
        RedisDriver._safe_call = _wrap_safe_call(RedisDriver._safe_call)    # type: ignore[method-assign]


# ── Cache ─────────────────────────────────────────────────────────────────────

_CACHE_METHODS = ("get", "set", "put", "remember", "forget", "flush", "has", "missing", "pull", "increment", "decrement", "forever")
_in_cache: ContextVar[bool] = ContextVar("forgeapi_devtools_in_cache", default=False)


def _cache_hit(op: str, args: tuple[Any, ...], kwargs: dict[str, Any], result: Any, computed: bool) -> bool | None:
    """For a read: was the value there.  ``None`` for the calls that do not read."""
    if op in ("get", "pull"):
        default = args[1] if len(args) > 1 else kwargs.get("default")
        return result is not default
    if op == "has":
        return bool(result)
    if op == "missing":
        return not result
    if op == "remember":
        return not computed             # the function ran only when the value was missing
    return None


def _wrap_cache(op: str, original: Any) -> Any:
    @functools.wraps(original)
    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_cache.get():             # the cache calling itself (put -> set, remember -> get): the outer call is the one recorded
            return await original(self, *args, **kwargs)
        computed = False
        if op == "remember":
            fn = args[1] if len(args) > 1 else kwargs.get("fn")
            if fn is not None:
                if inspect.iscoroutinefunction(fn):
                    async def traced_async(*a: Any, **k: Any) -> Any:
                        nonlocal computed
                        computed = True
                        return await fn(*a, **k)
                    traced: Any = traced_async
                else:
                    def traced_sync(*a: Any, **k: Any) -> Any:
                        nonlocal computed
                        computed = True
                        return fn(*a, **k)
                    traced = traced_sync
                if len(args) > 1:
                    args = (args[0], traced, *args[2:])
                else:
                    kwargs = {**kwargs, "fn": traced}
        entry = current.get()
        location = _caller_location()
        token = _in_cache.set(True)
        started = time.perf_counter()
        result: Any = None
        error: str | None = None
        try:
            result = await original(self, *args, **kwargs)
            return result
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:200]
            raise
        finally:
            _in_cache.reset(token)
            ttl = None
            if op in ("set", "put"):
                ttl = args[2] if len(args) > 2 else kwargs.get("ttl", getattr(self, "_default_ttl", None))
                ttl = ttl if isinstance(ttl, int) else getattr(self, "_default_ttl", None)
            cache_ops.add(CacheOp(
                id=uuid.uuid4().hex,
                timestamp=datetime.now(timezone.utc).isoformat(),
                op=op,
                key=str(args[0] if args else kwargs.get("key", "")),
                hit=None if error else _cache_hit(op, args, kwargs, result, computed),
                ttl=ttl,
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
                caller=location,
                request=f"{entry.method} {entry.path}" if entry else None,
                error=error,
            ))
    setattr(wrapper, _PATCHED, True)
    return wrapper


def install_cache_hook() -> None:
    """Record every call of the ``Cache`` facade: what, which key, hit or miss, how long, and where from."""
    from forgeapi.cache.cache import _Cache

    for op in _CACHE_METHODS:
        method = getattr(_Cache, op)
        if not getattr(method, _PATCHED, False):
            setattr(_Cache, op, _wrap_cache(op, method))


# ── Mail ──────────────────────────────────────────────────────────────────────

def _wrap_deliver(original: Any) -> Any:
    @functools.wraps(original)
    async def deliver(self: Any, message: Any) -> Any:
        entry = current.get()
        location = _caller_location()
        started = time.perf_counter()
        error: str | None = None
        try:
            return await original(self, message)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
            raise
        finally:
            mails.add(MailRecord(
                id=uuid.uuid4().hex,
                timestamp=datetime.now(timezone.utc).isoformat(),
                subject=message.subject,
                from_address=(f"{message.from_name} <{message.from_address}>" if message.from_name else message.from_address),
                to=list(message.to), cc=list(message.cc), bcc=list(message.bcc),
                text=message.text[:20000] if message.text else None,
                html=message.html[:50000] if message.html else None,
                attachments=[a.filename for a in message.attachments],
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
                caller=location,
                request=f"{entry.method} {entry.path}" if entry else None,
                error=error,
            ))
    setattr(deliver, _PATCHED, True)
    return deliver


def install_mail_hook() -> None:
    """Record every message handed to the mail driver (``Mail.send`` and the queue's mail job both end in ``deliver``)."""
    from forgeapi.mail.mail import _Mail

    if not getattr(_Mail.deliver, _PATCHED, False):
        _Mail.deliver = _wrap_deliver(_Mail.deliver)        # type: ignore[method-assign]
