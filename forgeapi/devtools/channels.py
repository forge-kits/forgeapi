"""Broadcast channels: who listens, who sends, and the recent events."""
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

from .hooks import handler_place, tracked_managers
from .store import broadcasts

SHOWN_EVENTS = 100


def _target(url: str | None) -> str | None:
    """``redis://user:secret@localhost:6379/0`` -> ``localhost:6379/0``: never the login or the password."""
    if not url:
        return None
    parts = urlsplit(url)
    return f"{parts.hostname or '?'}{':' + str(parts.port) if parts.port else ''}{parts.path}"


def _managers() -> list[Any]:
    """The broadcast managers of the app (see ``tracked_managers``); the global one if none was tracked."""
    found = tracked_managers()
    if not found:
        try:
            from forgeapi.broadcasting import facade

            found = [facade.get()]
        except Exception:           # "broadcast" is not in config/app.py
            pass
    return found


def _listeners(driver: Any) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {}
    for channel, handlers in (getattr(driver, "_handlers", None) or {}).items():
        rows[channel] = []
        for handler in handlers:
            file, line = handler_place(handler)
            rows[channel].append({
                "handler": f"{getattr(handler, '__module__', '?')}.{getattr(handler, '__qualname__', repr(handler))}",
                "file": file,
                "line": line,
            })
    return rows


def _merge(listeners: dict[str, list[dict[str, Any]]], more: dict[str, list[dict[str, Any]]]) -> None:
    for channel, found in more.items():
        listeners.setdefault(channel, []).extend(found)


def describe_broadcasts() -> dict[str, Any]:
    """The managers, every channel with its listeners and senders, and the newest events."""
    events = broadcasts.all()
    used = {e.namespace for e in events}
    everything = _managers()
    # An unused manager (Core makes a default one even when the project builds its own) would only be noise
    relevant = [m for m in everything
                if _listeners(getattr(m, "_driver", None)) or getattr(m, "_listen_task", None)
                or _namespace_of(m) in used] or everything

    managers: list[dict[str, Any]] = []
    listeners: dict[str, list[dict[str, Any]]] = {}
    for manager in relevant:
        driver = getattr(manager, "_driver", None)
        task = getattr(manager, "_listen_task", None)
        managers.append({
            "driver": type(driver).__name__ if driver is not None else None,
            "mode": getattr(driver, "_mode", None),
            "namespace": _namespace_of(manager),
            "target": _target(getattr(driver, "_url", None)),
            "listening": bool(task and not task.done()),         # this process is subscribed
        })
        _merge(listeners, _listeners(driver))

    channels: dict[str, dict[str, Any]] = {
        name: {"channel": name, "listeners": found, "senders": Counter(), "events": 0, "errors": 0, "last_at": None}
        for name, found in listeners.items()
    }
    for event in events:                                      # newest first
        row = channels.setdefault(event.channel, {"channel": event.channel, "listeners": [], "senders": Counter(),
                                                  "events": 0, "errors": 0, "last_at": None})
        row["events"] += 1
        row["errors"] += 1 if event.emit_error or any(d.error for d in event.deliveries) else 0
        row["last_at"] = row["last_at"] or event.timestamp
        row["senders"][event.sender or "another process"] += 1
    return {
        "configured": bool(everything),
        "managers": managers,
        "channels": sorted(
            ({**row, "senders": [{"where": where, "count": n} for where, n in row["senders"].most_common()]}
             for row in channels.values()), key=lambda r: r["channel"]),
        "events": [e.detail() for e in events[:SHOWN_EVENTS]],
    }


def _namespace_of(manager: Any) -> str | None:
    return getattr(getattr(manager, "_driver", None), "_namespace", None)
