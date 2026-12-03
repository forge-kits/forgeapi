"""The scheduler: the tasks of ``schedule.py`` and what the worker has recorded about their runs."""
import importlib.util
import sys
from pathlib import Path
from typing import Any

from forgeapi.config import config
from forgeapi.support.clock import config_timezone, wall_clock_now

from .hooks import handler_place
from .wall import ago, at

_loaded: dict[str, tuple[Any | None, str | None]] = {}      # schedule file -> (scheduler, error), read once


def _load(path: Path) -> tuple[Any | None, str | None]:
    """Import ``schedule.py`` (as ``schedule:list`` does) to know the tasks and their functions.

    The scheduler runs as its own process with ``forgeapi runserver``, so the web process does not have it.
    Loading the file only builds the ``Scheduler``: nothing is started.  Done once: a reload restarts the server.
    """
    key = str(path.resolve())
    if key not in _loaded:
        try:
            cwd = str(Path.cwd())
            if cwd not in sys.path:
                sys.path.insert(0, cwd)
            spec = importlib.util.spec_from_file_location("_forgeapi_devtools_schedule", path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            scheduler = getattr(module, "scheduler", None)
            _loaded[key] = (scheduler, None if scheduler is not None else f"'{path}' defines no `scheduler` variable.")
        except Exception as exc:
            _loaded[key] = (None, f"{type(exc).__name__}: {exc}")
    return _loaded[key]


def _describe(job: Any) -> str | None:
    from forgeapi.cli.commands.schedule_cmd import ScheduleCommand

    try:
        return str(ScheduleCommand._describe_schedule(job))
    except Exception:
        return None


def _function(job: Any) -> dict[str, Any] | None:
    fn = getattr(job, "_fn", None)
    if fn is None:
        return None
    file, line = handler_place(fn)
    return {"name": f"{getattr(fn, '__module__', '?')}.{getattr(fn, '__qualname__', repr(fn))}", "file": file, "line": line}


async def describe_schedule() -> dict[str, Any]:
    """Every task with its schedule, next and last run and status."""
    cfg = config()
    if not cfg.provided("scheduler"):
        return {"configured": False, "file": None, "error": None, "db_error": None, "tasks": []}

    path = Path(cfg.scheduler.schedule)
    scheduler, error = _load(path) if path.exists() else (None, f"'{path}' not found.")
    registry: dict[str, Any] = scheduler.registry if scheduler is not None else {}
    now = scheduler.now() if scheduler is not None else wall_clock_now(config_timezone())

    records: list[Any] = []
    db_error: str | None = None
    try:
        from forgeapi.scheduling.models import ScheduledTask

        records = await ScheduledTask.all().order_by("name")
    except Exception as exc:        # the table does not exist: "forgeapi.scheduling.models" is not in config/database.py
        db_error = f"{type(exc).__name__}: {exc}"[:200]

    tasks: list[dict[str, Any]] = []
    for record in records:
        job = registry.get(record.name)
        tasks.append({
            "name": record.name,
            "schedule": _describe(job) if job is not None else record.schedule_type,
            "enabled": record.is_enabled,
            "next_run": at(record.next_run_at), "next_in": ago(record.next_run_at, now),
            "last_run": at(record.last_run_at), "last_ago": ago(record.last_run_at, now),
            "status": record.last_status,
            "error": record.last_error,
            "running_since": at(record.running_since),
            "config": record.schedule_config,
            "function": _function(job) if job is not None else None,
            "without_overlapping": getattr(job, "_overlap_ttl", None) is not None,
            "synced": True,
        })
    recorded = {t["name"] for t in tasks}
    for name, job in sorted(registry.items()):      # defined in schedule.py, but the worker has not synced it yet
        if name not in recorded:
            tasks.append({
                "name": name, "schedule": _describe(job), "enabled": True, "next_run": None, "next_in": None,
                "last_run": None, "last_ago": None, "status": None, "error": None, "running_since": None,
                "config": getattr(job, "_schedule_config", {}), "function": _function(job),
                "without_overlapping": getattr(job, "_overlap_ttl", None) is not None, "synced": False,
            })
    return {"configured": True, "file": str(path), "error": error, "db_error": db_error, "tasks": tasks}
