"""Dependencies of WebSocket handlers, resolved for each message.

FastAPI resolves the dependencies of a route once, when the connection is opened.  A handler of a
:class:`~forgeapi.websocket.WebSocketController` is called for every message, so its dependencies
(``user: CurrentUser``, ``actor=RequirePermission(...)``) are resolved here, each time: a session that
was revoked or a permission that was taken away is noticed on the next message.

Only what makes sense on a socket is supported.  A dependency function may ask for

* the connection: a parameter annotated ``HTTPConnection``, ``WebSocket`` (or ``Request``, which then
  gets the WebSocket),
* other dependencies: ``Annotated[..., Depends(...)]`` or ``= Depends(...)``,
* nothing else without a default (no query, header or body parameters).
"""
import inspect
import typing
from collections.abc import Callable
from typing import Any

from fastapi import params
from fastapi.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection

from forgeapi.exceptions import ForgeAPIConfigError

_EMPTY = inspect.Parameter.empty


def dependency_of(annotation: Any, default: Any = _EMPTY) -> Callable[..., Any] | None:
    """The function behind ``Annotated[T, Depends(f)]`` or ``= Depends(f)``, or ``None`` for a plain parameter."""
    if typing.get_origin(annotation) is typing.Annotated:
        args = typing.get_args(annotation)
        for meta in args[1:]:
            if isinstance(meta, params.Depends):
                return meta.dependency or args[0]       # Depends() with no function: the annotated class
    if isinstance(default, params.Depends):
        return default.dependency or (annotation if annotation is not _EMPTY else None)
    return None


def _is_connection(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, HTTPConnection)


def _hints(call: Any) -> dict[str, Any]:
    target = call if inspect.isroutine(call) else getattr(type(call), "__call__", call)
    try:
        return typing.get_type_hints(target, include_extras=True)
    except Exception:                       # a forward reference that cannot be resolved here
        return {}


async def resolve(call: Callable[..., Any], connection: HTTPConnection, cache: dict[Any, Any]) -> Any:
    """Call the dependency *call* with its own dependencies resolved.  *cache* holds the answers of one message."""
    if call in cache:
        return cache[call]
    hints = _hints(call)
    kwargs: dict[str, Any] = {}
    for name, param in inspect.signature(call).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        annotation = hints.get(name, param.annotation)
        nested = dependency_of(annotation, param.default)
        if nested is not None:
            kwargs[name] = await resolve(nested, connection, cache)
        elif _is_connection(annotation):
            kwargs[name] = connection
        elif param.default is _EMPTY:
            raise ForgeAPIConfigError(
                f"Cannot resolve parameter '{name}' of the dependency "
                f"{getattr(call, '__qualname__', repr(call))} on a WebSocket.",
                hint="On a WebSocket a dependency may take the connection (HTTPConnection or WebSocket), "
                     "other dependencies, and parameters that have a default.",
            )
    function = call if inspect.isroutine(call) else getattr(call, "__call__", call)
    if inspect.iscoroutinefunction(function):
        result = await call(**kwargs)
    else:
        result = await run_in_threadpool(call, **kwargs)
        if inspect.isawaitable(result):
            result = await result
    cache[call] = result
    return result


async def resolve_all(dependencies: dict[str, Callable[..., Any]], connection: HTTPConnection) -> dict[str, Any]:
    """``{parameter name: value}`` for the dependencies of one handler call; a shared one is evaluated once."""
    cache: dict[Any, Any] = {}
    return {name: await resolve(call, connection, cache) for name, call in dependencies.items()}
