"""What the app did, seen across requests: SQL queries, log lines, unhandled exceptions, sent mail."""
import dataclasses
from typing import Any

from .store import exceptions, mails, store

SHOWN = 500


def _origin(entry: Any) -> dict[str, Any]:
    return {"request_id": entry.id, "request": f"{entry.method} {entry.path}", "request_time": entry.timestamp}


def describe_queries() -> dict[str, Any]:
    """The newest SQL queries of the recorded requests, newest request first."""
    rows = [{**_origin(e), "n": i, **dataclasses.asdict(q)} for e in store.all() for i, q in enumerate(e.queries)]
    return {"total": len(rows), "total_ms": round(sum(r["duration_ms"] for r in rows), 3), "queries": rows[:SHOWN]}


def describe_logs() -> dict[str, Any]:
    """The newest log lines of the recorded requests.  Lines logged outside a request are not recorded."""
    rows = [{**_origin(e), "n": i, **dataclasses.asdict(line)} for e in store.all() for i, line in enumerate(e.logs)]
    return {"total": len(rows), "logs": rows[:SHOWN]}


def describe_exceptions() -> list[dict[str, Any]]:
    return [dataclasses.asdict(x) for x in exceptions.all()]


def describe_mail() -> list[dict[str, Any]]:
    return [dataclasses.asdict(m) for m in mails.all()]
