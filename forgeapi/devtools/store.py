"""What the dashboard remembers: the last requests with their SQL queries and log lines, in memory."""
import dataclasses
from collections import deque
from dataclasses import dataclass, field
from typing import Any

MAX_REQUESTS = 200


@dataclass
class SqlRecord:
    sql: str
    params: Any
    duration_ms: float
    location: str


@dataclass
class LogRecord:
    level: str
    logger: str
    message: str
    time: str


@dataclass
class RequestEntry:
    id: str
    method: str
    path: str
    query_string: str
    client: str | None
    headers: dict[str, str]
    payload: Any
    timestamp: str
    status: int | None = None
    duration_ms: float | None = None
    queries: list[SqlRecord] = field(default_factory=list)
    logs: list[LogRecord] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        """The row of the request list."""
        return {
            "id": self.id,
            "method": self.method,
            "path": self.path,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "timestamp": self.timestamp,
            "queries": len(self.queries),
            "queries_ms": round(sum(q.duration_ms for q in self.queries), 3),
            "logs": len(self.logs),
        }

    def detail(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class RequestStore:
    """The newest ``limit`` requests, newest first."""

    def __init__(self, limit: int = MAX_REQUESTS) -> None:
        self._items: deque[RequestEntry] = deque(maxlen=limit)

    def add(self, entry: RequestEntry) -> None:
        self._items.appendleft(entry)

    def all(self) -> list[RequestEntry]:
        return list(self._items)

    def get(self, entry_id: str) -> RequestEntry | None:
        return next((e for e in self._items if e.id == entry_id), None)

    def clear(self) -> None:
        self._items.clear()


store = RequestStore()


MAX_BROADCASTS = 200


@dataclass
class Delivery:
    """One listener that received an event."""

    handler: str
    file: str | None
    line: int | None
    duration_ms: float
    error: str | None = None


@dataclass
class BroadcastEvent:
    """One event on a broadcast channel: who sent it, with what, and who received it."""

    id: str
    timestamp: str
    channel: str
    payload: Any
    signature: str                  # channel + payload as the driver sends it: pairs a delivery with its emit
    sender: str | None              # file:line of the emit, None for an event that came from another process
    request: str | None             # "POST /api/v1/orders" when the emit ran inside a request
    local: bool = True              # False: received here, sent by another process
    namespace: str | None = None    # the channel prefix of the manager it went through
    emit_ms: float | None = None
    emit_error: str | None = None
    deliveries: list[Delivery] = field(default_factory=list)

    def detail(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data.pop("signature")
        return data


class BroadcastStore:
    """The newest broadcast events, newest first."""

    def __init__(self, limit: int = MAX_BROADCASTS) -> None:
        self._items: deque[BroadcastEvent] = deque(maxlen=limit)

    def add(self, event: BroadcastEvent) -> None:
        self._items.appendleft(event)

    def all(self) -> list[BroadcastEvent]:
        return list(self._items)

    def clear(self) -> None:
        self._items.clear()

    def find_sent(self, channel: str, signature: str, handler: str) -> BroadcastEvent | None:
        """The newest event sent from this process on *channel* that *handler* has not received yet."""
        for event in self._items:
            if (event.local and event.channel == channel and event.signature == signature
                    and all(d.handler != handler for d in event.deliveries)):
                return event
        return None


broadcasts = BroadcastStore()


MAX_CACHE_OPS = 200


@dataclass
class CacheOp:
    """One call of the ``Cache`` facade."""

    id: str
    timestamp: str
    op: str                         # get, set, remember, forget, ...
    key: str
    hit: bool | None                # for reads: was the value there; None for the rest
    ttl: int | None
    duration_ms: float
    caller: str | None              # file:line of the call
    request: str | None             # "GET /api/v1/posts" when it ran inside a request
    error: str | None = None


class CacheStore:
    """The newest cache calls, newest first."""

    def __init__(self, limit: int = MAX_CACHE_OPS) -> None:
        self._items: deque[CacheOp] = deque(maxlen=limit)

    def add(self, op: CacheOp) -> None:
        self._items.appendleft(op)

    def all(self) -> list[CacheOp]:
        return list(self._items)

    def clear(self) -> None:
        self._items.clear()


cache_ops = CacheStore()


class RingStore:
    """The newest ``limit`` records of one kind, newest first."""

    def __init__(self, limit: int) -> None:
        self._items: deque[Any] = deque(maxlen=limit)

    def add(self, item: Any) -> None:
        self._items.appendleft(item)

    def all(self) -> list[Any]:
        return list(self._items)

    def clear(self) -> None:
        self._items.clear()


@dataclass
class ExceptionRecord:
    """An exception that left a request unhandled."""

    id: str
    timestamp: str
    type: str
    message: str
    location: str | None            # file:line of the deepest application frame
    traceback: str
    request: str | None             # "POST /api/v1/orders"
    request_id: str | None


@dataclass
class MailRecord:
    """A message handed to the mail driver."""

    id: str
    timestamp: str
    subject: str
    from_address: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    text: str | None
    html: str | None
    attachments: list[str]
    duration_ms: float
    caller: str | None
    request: str | None
    error: str | None = None


exceptions = RingStore(100)
mails = RingStore(100)
