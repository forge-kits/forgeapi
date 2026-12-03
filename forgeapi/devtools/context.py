"""The request being recorded, visible to the SQL and log hooks that run inside it."""
from contextvars import ContextVar

from .store import RequestEntry

current: ContextVar[RequestEntry | None] = ContextVar("forgeapi_devtools_entry", default=None)
