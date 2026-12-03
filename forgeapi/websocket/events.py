"""Incoming WebSocket events: the ``@event`` decorator and the error codes of the message envelope."""
from collections.abc import Callable
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

#: Codes sent to the client as ``{"type": "error", "data": {"code": ..., "detail": ...}}``.
ERROR_INVALID_JSON = "invalid_json"
ERROR_INVALID_MESSAGE = "invalid_message"
ERROR_UNKNOWN_EVENT = "unknown_event"
ERROR_VALIDATION = "validation_error"

#: Close codes the controller uses.
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_POLICY = 1008
CLOSE_INTERNAL = 1011


def event(name: str) -> Callable[[F], F]:
    """Mark a controller method as the handler of the incoming event *name*.

    The client sends ``{"type": "<name>", "data": ...}``.  The handler takes at most one
    parameter besides ``self``: the ``data``, validated against its annotation::

        class MessageIn(BaseModel):
            text: str

        @event("message")
        async def message(self, data: MessageIn) -> None:
            await self.broadcast("message", {"text": data.text})

        @event("ping")
        async def ping(self) -> None:      # no data
            await self.send("pong")
    """
    def decorator(func: F) -> F:
        setattr(func, "_event", name)
        return func
    return decorator
