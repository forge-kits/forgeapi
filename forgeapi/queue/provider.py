from __future__ import annotations

import asyncio

from forgeapi.foundation import Provider
from forgeapi.logging import log

_log = log.channel("queue.provider")


class QueueProvider(Provider):
    """Runs a Queue worker in a background task.

    Activated when ``"queue"`` is in ``config/app.py``::

        # config/app.py
        "queue": {
            "queue": "default",  # queue name this worker processes
        },

    The provider starts ``Queue(name=...).work()`` on startup
    (an infinite poll loop) and cancels it on shutdown.

    Jobs must be dispatched via::

        from forgeapi.queue import dispatch
        await dispatch(MyJob(user_id=1))

    DB tables are created by Tortoise — add to ``config/database.py``::

        "models": ["database.models", "forgeapi.queue.models"]
    """

    _task: asyncio.Task | None = None
    _queue: str | None = None    # set by boot(): None when the worker runs as its own process

    def boot(self) -> None:
        from forgeapi.support.workers import workers_run_externally

        cfg = self.config.queue
        if workers_run_externally():
            _log.debug("QueueProvider: worker runs as a separate process, not starting it here")
            return

        self._queue = cfg.queue

    # ------------------------------------------------------------------

    async def startup(self) -> None:
        if self._queue is None:
            return
        from .queue import Queue

        worker = Queue(name=self._queue)
        self._task = asyncio.create_task(worker.work(), name=f"forgeapi:queue:{self._queue}")
        _log.info("QueueProvider: worker started  queue=%s", self._queue)

    async def shutdown(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._task is not None:
            self._task = None
            _log.info("QueueProvider: worker stopped")
