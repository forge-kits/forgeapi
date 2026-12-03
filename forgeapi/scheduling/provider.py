from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

from forgeapi.foundation import Provider
from forgeapi.logging import log

_log = log.channel("scheduling.provider")


class SchedulerProvider(Provider):
    """Loads ``schedule.py`` and runs the Scheduler in a background task.

    Activated when ``"scheduler"`` is in ``config/app.py``::

        # config/app.py
        "scheduler": {
            "schedule": "schedule.py",  # path to your schedule definition
        },

    Your ``schedule.py`` must define a ``scheduler`` variable::

        from forgeapi import Scheduler

        scheduler = Scheduler()
        scheduler.call(cleanup).every(30).name("cleanup")
        scheduler.call(report).daily_at("09:00").name("report")

    The provider calls ``scheduler.run()`` on startup (which syncs jobs to DB
    then loops until cancelled) and cancels the task on shutdown.
    """

    _task: asyncio.Task | None = None
    _scheduler = None            # set by boot(): None when the scheduler runs as its own process
    _label: str = ""

    def boot(self) -> None:
        from forgeapi.support.workers import workers_run_externally

        cfg = self.config.scheduler
        if workers_run_externally():
            _log.debug("SchedulerProvider: scheduler runs as a separate process, not starting it here")
            return

        schedule_path = Path(cfg.schedule)
        if not schedule_path.exists():
            _log.warning(
                "SchedulerProvider: schedule file '%s' not found — scheduler not started",
                cfg.schedule,
            )
            return

        scheduler = self._load_scheduler(schedule_path)
        if scheduler is None:
            return

        self._scheduler = scheduler
        self._label = cfg.schedule

    # ------------------------------------------------------------------

    def _load_scheduler(self, path: Path):
        spec = importlib.util.spec_from_file_location("_forgeapi_schedule", path)
        if spec is None or spec.loader is None:
            _log.error("SchedulerProvider: cannot load '%s'", path)
            return None
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            _log.error("SchedulerProvider: error executing '%s': %s", path, exc)
            return None

        scheduler = getattr(module, "scheduler", None)
        if scheduler is None:
            _log.error(
                "SchedulerProvider: '%s' must define a `scheduler` variable "
                "(e.g. scheduler = Scheduler())",
                path,
            )
            return None
        return scheduler

    async def startup(self) -> None:
        if self._scheduler is None:
            return
        self._task = asyncio.create_task(self._scheduler.run(), name="forgeapi:scheduler")
        _log.info("SchedulerProvider: started  schedule=%s", self._label)

    async def shutdown(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._task is not None:
            self._task = None
            _log.info("SchedulerProvider: stopped")
