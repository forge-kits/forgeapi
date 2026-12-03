# NOTE: no ``from __future__ import annotations`` here. FastAPI reads the annotations of the
# generated ``serve`` handler at runtime, and string annotations would be resolved against the
# wrong module.
import inspect
import json
import typing
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar

from fastapi import HTTPException, WebSocket
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter, ValidationError
from starlette.websockets import WebSocketDisconnect, WebSocketState

from forgeapi.controllers import Controller, route
from forgeapi.exceptions import ForgeAPIConfigError
from forgeapi.logging import log
from forgeapi.policies import gate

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
        if len(list(inspect.signature(fn).parameters)) > 2:
            raise ForgeAPIConfigError(
                f"{cls.__name__}.{attr} takes more than one parameter besides self.",
                hint="An @event handler takes only the validated 'data'.",
            )
        if name in events:
            raise ForgeAPIConfigError(
                f"{cls.__name__}: event '{name}' is handled by both '{events[name]}' and '{attr}'.",
                hint="One event, one handler.",
            )
        events[name] = attr
    return events


class WebSocketController(Controller):
    """A controller for one WebSocket endpoint: auth, guards, policies and event dispatch.

    One instance serves one connection, so ``self.user`` and ``self.websocket`` are that
    connection's::

        class ChatController(WebSocketController):
            prefix = "/chat"                  # the endpoint is /chat/ws
            auth = CurrentUser                # optional: the user is then self.user

            async def on_connect(self) -> None:
                await self.send("welcome", {"user": self.user.id})

            @event("message")
            async def message(self, data: MessageIn) -> None:
                await self.authorize("send", Room)           # raises 403 -> error to the client
                await self.broadcast("message", {"text": data.text})

    Messages are JSON ``{"type": "<event>", "data": ...}`` both ways.  Problems with a message
    (bad JSON, unknown event, invalid data, a refused ``authorize``) come back as
    ``{"type": "error", "data": {"code": ..., "detail": ...}}`` and the connection stays open.

    ``guards`` and ``auth`` run before the handshake is accepted, so a client without access
    gets an HTTP 401 or 403 and never sees an open socket.

    The registry of connections lives in the memory of one process.  With several workers a
    ``broadcast`` reaches only the clients connected to the same worker.
    """

    #: Path of the endpoint, relative to ``prefix``.
    path: ClassVar[str] = "/ws"
    #: An ``Annotated`` auth dependency (``CurrentUser``, ``guard("x").current_user()``).
    #: When set, the authenticated user is ``self.user``.
    auth: ClassVar[Any] = None
    #: Allowed ``Origin`` values, ``None`` to skip the check.  Browsers always send ``Origin``,
    #: so with a cookie session this blocks other sites from opening the socket as the user.
    #: A client with no ``Origin`` header (not a browser) is let through.
    allowed_origins: ClassVar[list[str] | None] = None

    connections: ClassVar["ConnectionRegistry[WebSocketController]"]
    #: The route handler FastAPI calls for a connection.  Built for each subclass, see ``__init_subclass__``.
    serve: ClassVar[Callable[..., Awaitable[None]]]
    _events: ClassVar[dict[str, str]]
    _adapters: ClassVar[dict[str, TypeAdapter[Any] | None]]

    websocket: WebSocket
    user: Any

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.connections = ConnectionRegistry()
        cls._events = _collect_events(cls)
        cls._adapters = {}

        # The route handler is built per class: its path is ``cls.path`` and, when ``auth`` is
        # set, it has a ``user`` parameter typed with that dependency so FastAPI resolves it.
        if cls.auth is None:
            async def serve(self: "WebSocketController", websocket: WebSocket) -> None:
                await self._serve(websocket, None)
        else:
            async def serve(self: "WebSocketController", websocket: WebSocket, user: Any) -> None:  # type: ignore[misc]
                await self._serve(websocket, user)
            serve.__annotations__["user"] = cls.auth

        serve.__qualname__ = f"{cls.__qualname__}.serve"
        cls.serve = route.ws(cls.path)(serve)

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    async def on_connect(self) -> None:
        """Called once the handshake is accepted.  Raise ``HTTPException`` or call :meth:`close` to refuse."""

    async def on_disconnect(self, code: int) -> None:
        """Called once when the connection ends, whoever ended it.  *code* is the close code."""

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
    # Authorization
    # ------------------------------------------------------------------

    async def authorize(self, action: str, subject: Any = None) -> None:
        """``gate.authorize(self.user, action, subject)``: raises 403 when the policy denies."""
        await gate.authorize(self.user, action, subject)

    # ------------------------------------------------------------------
    # Connection loop
    # ------------------------------------------------------------------

    def _origin_allowed(self, websocket: WebSocket) -> bool:
        allowed = type(self).allowed_origins
        if allowed is None or "*" in allowed:
            return True
        origin = websocket.headers.get("origin")
        return origin is None or origin in allowed

    async def _serve(self, websocket: WebSocket, user: Any) -> None:
        cls = type(self)
        if not self._origin_allowed(websocket):
            _log.warning("WebSocket origin rejected", origin=websocket.headers.get("origin"), path=websocket.url.path)
            await websocket.close(code=CLOSE_FORBIDDEN)       # before accept: the handshake is refused
            return

        self.websocket = websocket
        self.user = user
        await websocket.accept()
        cls.connections.add(self)
        code = 1000
        try:
            await self.on_connect()
            while websocket.application_state == WebSocketState.CONNECTED:
                await self._handle_next_message()
        except WebSocketDisconnect as exc:
            code = exc.code
        except HTTPException as exc:                          # refused in on_connect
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
        adapter = self._adapter(method)
        args: list[Any] = []
        if adapter is not None:
            try:
                args.append(adapter.validate_python(data))
            except ValidationError as exc:
                detail = jsonable_encoder(exc.errors(include_url=False, include_context=False, include_input=False))
                await self.send_error(ERROR_VALIDATION, detail)
                return
        try:
            await getattr(self, method)(*args)
        except HTTPException as exc:
            await self.send_error(f"http_{exc.status_code}", exc.detail)

    @classmethod
    def _adapter(cls, method: str) -> TypeAdapter[Any] | None:
        """Pydantic adapter for the ``data`` parameter of *method*, or ``None`` when it has none."""
        if method not in cls._adapters:
            fn = getattr(cls, method)
            params = list(inspect.signature(fn).parameters.values())[1:]
            if not params:
                cls._adapters[method] = None
            else:
                hints = typing.get_type_hints(fn)
                cls._adapters[method] = TypeAdapter(hints.get(params[0].name, Any))
        return cls._adapters[method]
