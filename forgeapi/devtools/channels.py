"""Broadcast channels: who listens, who sends, and the recent events."""
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .hooks import handler_place, tracked_managers
from .store import broadcasts

SHOWN_EVENTS = 100

# Channels the code sends to, found in the modules the app has loaded: ``broadcast.emit("order:created", ...)`` or
# ``broadcast.emit(CH_ORDER_CREATED, ...)``.  A channel nobody has sent to yet (and nobody listens to) is otherwise unknown
# until its first event.  Only the files of loaded modules are read (no walk over the project, so no virtualenv, no tests,
# no dead code), a file again only when it changed, and a constant is looked up in the module itself (so imports work).
# A name built at run time (``f"order:{id}"``) is not found.
_EMIT = re.compile(r"""\b\w*broadcast\w*\.emit\(\s*(?:["']([^"'\n]+)["']|([A-Za-z_][\w.]*))""", re.IGNORECASE)
_SKIP_PARTS = {".venv", "venv", "site-packages", "node_modules", "__pycache__"}
_KEEP_PER_CHANNEL, _KEEP_RESULT_SECONDS = 10, 5.0
_result: tuple[float, dict[str, list[str]]] = (-_KEEP_RESULT_SECONDS, {})     # the last answer and when it was made
_file_calls: dict[str, tuple[int, list[tuple[int, str | None, str | None]]]] = {}    # path -> (mtime, [(line, literal, name)])


def _calls_in(path: Path) -> list[tuple[int, str | None, str | None]]:
    """The ``.emit(...)`` calls of one file: ``(line, "channel" or None, "NAME" or None)``.  Read again only when the file changed."""
    try:
        mtime = path.stat().st_mtime_ns
        cached = _file_calls.get(str(path))
        if cached and cached[0] == mtime:
            return cached[1]
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    calls: list[tuple[int, str | None, str | None]] = []
    if ".emit(" in text:                                     # most files have none: skip the per-line work
        for number, line in enumerate(text.splitlines(), 1):
            for literal, name in _EMIT.findall(line):
                calls.append((number, literal or None, name or None))
    _file_calls[str(path)] = (mtime, calls)
    return calls


def _constant(module: Any, dotted: str) -> str | None:
    """``CH_ORDER_CREATED`` or ``channels.CH_ORDER_CREATED`` as the string the module sees it as."""
    head, *rest = dotted.split(".")
    value = module.__dict__.get(head)
    for part in rest:
        value = getattr(value, part, None)
    return value if isinstance(value, str) else None


def _scan_emits() -> dict[str, list[str]]:
    """``{channel: ["app/orders.py:42", ...]}`` for the ``.emit(...)`` calls in the loaded modules under the working directory."""
    global _result
    if time.monotonic() - _result[0] < _KEEP_RESULT_SECONDS:        # the page asks every 2 seconds
        return _result[1]
    root = Path.cwd()
    found: dict[str, list[str]] = {}
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if not file or not file.endswith(".py"):
            continue
        path = Path(file)
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            continue                                         # not the project's own file
        if _SKIP_PARTS.intersection(parts):
            continue
        for number, literal, name in _calls_in(path):
            channel = literal or (_constant(module, name) if name else None)
            if channel:
                places = found.setdefault(channel, [])
                where = f"{'/'.join(parts)}:{number}"
                if len(places) < _KEEP_PER_CHANNEL and where not in places:
                    places.append(where)
    _result = (time.monotonic(), found)
    return found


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
    declared = _scan_emits()
    for name in declared:                                     # sent to in the code, maybe not run yet, maybe nobody listens
        channels.setdefault(name, {"channel": name, "listeners": [], "senders": Counter(), "events": 0, "errors": 0, "last_at": None})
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
            ({**row, "senders": [{"where": where, "count": n} for where, n in row["senders"].most_common()],
              "in_code": [w for w in declared.get(row["channel"], [])
                          if not any(w == seen or seen.startswith(w + " ") for seen in row["senders"])]}      # left: not seen running yet
             for row in channels.values()), key=lambda r: r["channel"]),
        "events": [e.detail() for e in events[:SHOWN_EVENTS]],
    }


def _namespace_of(manager: Any) -> str | None:
    return getattr(getattr(manager, "_driver", None), "_namespace", None)
