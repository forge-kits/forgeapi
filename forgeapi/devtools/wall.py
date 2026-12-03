"""Times of the scheduler and the queue, shown with ``support.Time``.

Two clocks are in play.  What the scheduler and the queue write on purpose (``next_run_at``, ``available_at``)
is naive wall-clock time (``support.clock``).  What Tortoise stamps itself (``auto_now_add``: ``created_at``,
``failed_at``) is on Tortoise's own clock, UTC with the default settings.
"""
from datetime import datetime

from tortoise import timezone

from forgeapi.support import Time
from forgeapi.support.clock import naive_wall


def at(value: datetime | None) -> str | None:
    """``2026-12-03 09:00:00``."""
    return None if value is None else Time.format(naive_wall(value))


def ago(value: datetime | None, now: datetime) -> str | None:
    """``in 5 minutes`` / ``2 hours ago``, against the wall-clock *now*."""
    return None if value is None else Time.human(naive_wall(value), relative_to=now)


def stamp(value: datetime | None) -> str | None:
    """A ``auto_now_add`` column as written by Tortoise (``UTC`` is added when it carries a timezone)."""
    return None if value is None else Time.format(value) + (" UTC" if value.tzinfo else "")


def stamp_ago(value: datetime | None) -> str | None:
    return None if value is None else Time.human(value, relative_to=timezone.now())
