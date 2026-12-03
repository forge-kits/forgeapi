# NOTE: no ``from __future__ import annotations`` here. FastAPI reads the annotations of the
# generated ``serve`` handler at runtime, and string annotations would be resolved against the
# wrong module.
import inspect
import json
import typing
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

from fastapi import HTTPException, WebSocket
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter, ValidationError
from starlette.websockets import WebSocketDisconnect, WebSocketState

from forgeapi.controllers import Controller, route
from forgeapi.exceptions import ForgeAPIConfigError
from forgeapi.logging import log

from .dependencies import dependency_of, resolve_all
from .events import (
    CLOSE_FORBIDDEN,
    CLOSE_INTERNAL,
    CLOSE_POLICY,
    CLOSE_UNAUTHORIZED,
    ERROR_INVALID_JSON,
    ERROR_INVALID_MESSAGE,
    ERROR_UNKNOWN_EVENT,
    ERROR_VALIDATION,
)
from .registry import ConnectionRegistry

_log = log.channel("websocket")

_HTTP_TO_CLOSE = {401: CLOSE_UNAUTHORIZED, 403: CLOSE_FORBIDDEN}
_EMPTY = inspect.Parameter.empty


@dataclass
class _Plan:
    """What a handler takes: the message data (events only) and its dependencies, by parameter name."""

    data: str | None = None
    adapter: TypeAdapter[Any] | None = None
    dependencies: dict[str, Callable[..., Any]] = field(default_factory=dict)


def _make_plan(fn: Callable[..., Any], *, takes_data: bool) -> _Plan:
    """Sort the parameters of a handler into dependencies and the one that receives the message data."""
    plan = _Plan()
    hints = typing.get_type_hints(fn, include_extras=True)       # NameError: a forward reference, retried later
    owner = getattr(fn, "__qualname__", repr(fn))
    for param in list(inspect.signature(fn).parameters.values())[1:]:        # without self
        annotation = hints.get(param.name, param.annotation)
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            raise ForgeAPIConfigError(f"{owner} takes *args or **kwargs.", hint="Name the parameters.")
        call = dependency_of(annotation, param.default)
        if call is not None:
            plan.dependencies[param.name] = call
        elif takes_data and plan.data is None:
            plan.data = param.name
            plan.adapter = TypeAdapter(Any if annotation is _EMPTY else annotation)
        else:
            raise ForgeAPIConfigError(
                f"{owner}: parameter '{param.name}' is not a dependency"
                + (" and the message data is already taken by another parameter." if takes_data else "."),
                hint="Besides the message data (one parameter, validated against its annotation), a handler takes "
                     "dependencies: 'user: CurrentUser', 'actor=RequirePermission(\"x\")'."
                     if takes_data else "on_connect takes only dependencies: 'user: CurrentUser'.",
            )
    return plan


def _collect_events(cls: type) -> dict[str, str]:
    """Map event name -> method name for every ``@event`` handler of *cls* (inherited ones too)."""
    events: dict[str, str] = {}
    for attr in dir(cls):
        fn = getattr(cls, attr, None)
        name = getattr(fn, "_event", None) if callable(fn) else None
        if name is None:
            continue
        if not inspect.iscoroutinefunction(fn):
            raise ForgeAPIConfigError(
                f"{cls.__name__}.{attr} is an @event handler but is not async.",
                hint="Declare it with 'async def'.",
            )
        if name in events:
            raise ForgeAPIConfigError(
                f"{cls.__name__}: event '{name}' is handled by both '{events[name]}' and '{attr}'.",
                hint="One event, one handler.",
            )
        events[name] = attr
    return events


class WebSocketController(Controller):
    """A controller for one WebSocket endpoint: guards, dependencies and policies like in an HTTP controller.

    ::

        class ChatController(WebSocketController):
            prefix = "/chat"                                  # the endpoint is {api_prefix}/chat/ws
            guards = [CurrentUser, RequirePermission("chat:use")]      # before the handshake is accepted

            async def on_connect(self, user: CurrentUser) -> None:
                await self.send("welcome", {"user": user.name})

            @event("message")
            async def message(self, data: MessageIn, user: CurrentUser) -> None:
                await gate.authorize(user, "send", Room)
                await self.broadcast("message", {"user": user.name, "text": data.text})

            @event("kick")
            async def kick(self, data: KickIn, actor=RequirePermission("chat:moderate")) -> None: ...

    ``guards`` work as in any controller and run before the handshake is accepted: a client without
    access gets an HTTP 401 or 403 and never sees an open socket.  Without ``guards`` the socket is open
    to everyone.

    The handlers ``on_connect`` and ``@event`` may take dependencies as parameters, exactly like a
    route does.  They are resolved for **each message** (see :mod:`.dependencies`), so a revoked
    session or a permission taken away is noticed on the next message, and a permission asked by
    one event is checked for that event only.

    Messages are JSON ``{"type": "<event>", "data": ...}`` both ways.  Problems with a message
    (bad JSON, unknown event, invalid data, a dependency or ``gate.authorize`` that refuses) come
    back as ``{"type": "error", "data": {"code": ..., "detail": ...}}`` and the connection stays open.

    One instance serves one connection.  The registry of connections lives in the memory of one
    process: with several workers a ``broadcast`` reaches only the clients of the same worker.
    """

    #: Path of the endpoint, relative to ``prefix``.
    path: ClassVar[str] = "/ws"
    #: Allowed ``Origin`` values, ``None`` to skip the check.  Browsers always send ``Origin``,
    #: so with a cookie session this blocks other sites from opening the socket as the user.
    #: A client with no ``Origin`` header (not a browser) is let through.
    allowed_origins: ClassVar[list[str] | None] = None

    connections: ClassVar["ConnectionRegistry[WebSocketController]"]
    #: The route handler FastAPI calls for a connection.  Built for each subclass, see ``__init_subclass__``.
    serve: ClassVar[Callable[..., Awaitable[None]]]
    _events: ClassVar[dict[str, str]]
    _plans: ClassVar[dict[str, _Plan]]

    websocket: WebSocket

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.connections = ConnectionRegistry()
        cls._events = _collect_events(cls)
        cls._plans = {}
        for method in ("on_connect", *cls._events.values()):         # mistakes show when the class is defined
            try:
                cls._plan_of(method)
            except NameError:
                pass                                                  # a forward reference: planned on first use

        # The route handler is built per class: its path is ``cls.path``.
        async def serve(self: "WebSocketController", websocket: WebSocket) -> None:
            await self._serve(websocket)

        serve.__qualname__ = f"{cls.__qualname__}.serve"
        cls.serve = route.ws(cls.path)(serve)

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    async def on_connect(self) -> None:
        """Runs once the handshake is accepted.  May take dependencies (``user: CurrentUser``).

        Raise ``HTTPException`` or call :meth:`close` to refuse.
        """

    async def on_disconnect(self, code: int) -> None:
        """Runs once when the connection ends, whoever ended it.  *code* is the close code."""

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    async def send(self, name: str, data: Any = None) -> None:
        """Send the event *name* to this client."""
        await self.websocket.send_json(jsonable_encoder({"type": name, "data": data}))

    async def broadcast(self, name: str, data: Any = None, *, include_self: bool = True) -> None:
        """Send the event *name* to every client connected to this controller class in this process."""
        for conn in type(self).connections:
            if conn is self and not include_self:
                continue
            try:
                await conn.send(name, data)
            except Exception as exc:   # a socket that died between the check and the send
                _log.warning("Dropping a dead WebSocket connection", error=str(exc))
                type(self).connections.discard(conn)

    async def send_error(self, code: str, detail: Any = None) -> None:
        """Send ``{"type": "error", "data": {"code": code, "detail": detail}}`` to this client."""
        await self.send("error", {"code": code, "detail": detail})

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        """Close the connection (does nothing if it is already closed)."""
        if self.websocket.application_state == WebSocketState.CONNECTED:
            await self.websocket.close(code=code, reason=reason)

    # ------------------------------------------------------------------
    # Connection loop
    # ------------------------------------------------------------------

    @classmethod
    def _plan_of(cls, method: str) -> _Plan:
        plan = cls._plans.get(method)
        if plan is None:
            plan = cls._plans[method] = _make_plan(getattr(cls, method), takes_data=method != "on_connect")
        return plan

    def _origin_allowed(self, websocket: WebSocket) -> bool:
        allowed = type(self).allowed_origins
        if allowed is None or "*" in allowed:
            return True
        origin = websocket.headers.get("origin")
        return origin is None or origin in allowed

    async def _serve(self, websocket: WebSocket) -> None:
        cls = type(self)
        if not self._origin_allowed(websocket):
            _log.warning("WebSocket origin rejected", origin=websocket.headers.get("origin"), path=websocket.url.path)
            await websocket.close(code=CLOSE_FORBIDDEN)       # before accept: the handshake is refused
            return

        self.websocket = websocket
        await websocket.accept()
        cls.connections.add(self)
        code = 1000
        try:
            await self.on_connect(**await resolve_all(cls._plan_of("on_connect").dependencies, websocket))
            while websocket.application_state == WebSocketState.CONNECTED:
                await self._handle_next_message()
        except WebSocketDisconnect as exc:
            code = exc.code
        except HTTPException as exc:                          # refused in on_connect (or by one of its dependencies)
            code = _HTTP_TO_CLOSE.get(exc.status_code, CLOSE_POLICY)
            await self.close(code, str(exc.detail))
        except Exception as exc:
            code = CLOSE_INTERNAL
            _log.error("WebSocket handler failed", path=websocket.url.path, exc_info=exc)
            await self.close(code)
        finally:
            cls.connections.discard(self)
            try:
                await self.on_disconnect(code)
            except Exception as exc:
                _log.error("on_disconnect failed", path=websocket.url.path, exc_info=exc)

    async def _handle_next_message(self) -> None:
        frame = await self.websocket.receive()
        if frame["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(frame.get("code", 1000), frame.get("reason"))
        text = frame.get("text")
        if text is None:
            await self.send_error(ERROR_INVALID_MESSAGE, "Only text frames are supported.")
            return
        try:
            message = json.loads(text)
        except ValueError:
            await self.send_error(ERROR_INVALID_JSON, "The message is not valid JSON.")
            return
        if not isinstance(message, dict) or not isinstance(message.get("type"), str):
            await self.send_error(ERROR_INVALID_MESSAGE, 'Expected {"type": "<event>", "data": ...}.')
            return

        method = type(self)._events.get(message["type"])
        if method is None:
            await self.send_error(ERROR_UNKNOWN_EVENT, f"No handler for '{message['type']}'.")
            return
        await self._dispatch(method, message.get("data"))

    async def _dispatch(self, method: str, data: Any) -> None:
        """Run an ``@event`` handler: its dependencies first (an unauthorised client learns nothing about the data)."""
        plan = type(self)._plan_of(method)
        try:
            kwargs = await resolve_all(plan.dependencies, self.websocket)
            if plan.adapter is not None and plan.data is not None:
                try:
                    kwargs[plan.data] = plan.adapter.validate_python(data)
                except ValidationError as exc:
                    detail = jsonable_encoder(exc.errors(include_url=False, include_context=False, include_input=False))
                    await self.send_error(ERROR_VALIDATION, detail)
                    return
            await getattr(self, method)(**kwargs)
        except HTTPException as exc:
            await self.send_error(f"http_{exc.status_code}", exc.detail)
