"""The queue: waiting, delayed, running and failed jobs, read from the tables the worker uses."""
from typing import Any

from forgeapi.config import config
from forgeapi.support.clock import config_queue_retry_after, config_timezone, naive_wall, to_db, wall_clock_now

from .bodies import clip
from .wall import ago, at, stamp, stamp_ago

SHOWN_JOBS = 100
SHOWN_FAILED = 50


def _job(record: Any, now: Any, retry_after: int) -> dict[str, Any]:
    payload = record.payload if isinstance(record.payload, dict) else {}
    if record.reserved_at is not None:
        stuck = (now - naive_wall(record.reserved_at)).total_seconds() > retry_after
        state = "stuck" if stuck else "reserved"
    elif naive_wall(record.available_at) > now:
        state = "delayed"
    else:
        state = "pending"
    return {
        "id": record.id, "queue": record.queue, "class": payload.get("class") or "?", "state": state,
        "attempts": record.attempts,
        "available_at": at(record.available_at), "available_in": ago(record.available_at, now),
        "reserved_at": at(record.reserved_at), "created_at": stamp(record.created_at),
        "data": clip(payload.get("data")),
    }


async def _by_queue(model: Any, **filters: Any) -> dict[str, int]:
    from tortoise.functions import Count

    rows = await model.filter(**filters).annotate(n=Count("id")).group_by("queue").values("queue", "n")
    return {row["queue"]: row["n"] for row in rows}


async def describe_queue() -> dict[str, Any]:
    """Counts per state and queue, the newest jobs, and the failed ones with their exceptions."""
    configured = config().provided("queue")
    try:
        from forgeapi.queue.models import FailedJob, JobRecord

        now = wall_clock_now(config_timezone())
        db_now = to_db(now)
        retry_after = config_queue_retry_after()
        pending = await _by_queue(JobRecord, reserved_at__isnull=True, available_at__lte=db_now)
        delayed = await _by_queue(JobRecord, reserved_at__isnull=True, available_at__gt=db_now)
        reserved = await _by_queue(JobRecord, reserved_at__isnull=False)
        failed = await _by_queue(FailedJob)
        jobs = [_job(r, now, retry_after) for r in await JobRecord.all().order_by("-id").limit(SHOWN_JOBS)]
        failures = [{
            "id": f.id, "uuid": str(f.uuid), "queue": f.queue,
            "class": (f.payload.get("class") if isinstance(f.payload, dict) else None) or "?",
            "failed_at": stamp(f.failed_at), "failed_ago": stamp_ago(f.failed_at),
            "exception": f.exception, "data": clip(f.payload.get("data") if isinstance(f.payload, dict) else None),
        } for f in await FailedJob.all().order_by("-id").limit(SHOWN_FAILED)]
    except Exception as exc:        # the tables do not exist: "forgeapi.queue.models" is not in config/database.py
        return {"configured": configured, "error": f"{type(exc).__name__}: {exc}"[:240], "totals": None,
                "queues": [], "jobs": [], "failed": []}

    queue_names = sorted(set(pending) | set(delayed) | set(reserved) | set(failed))
    return {
        "configured": configured,
        "error": None,
        "retry_after": retry_after,
        "totals": {"pending": sum(pending.values()), "delayed": sum(delayed.values()),
                   "reserved": sum(reserved.values()), "failed": sum(failed.values())},
        "queues": [{"queue": q, "pending": pending.get(q, 0), "delayed": delayed.get(q, 0),
                    "reserved": reserved.get(q, 0), "failed": failed.get(q, 0)} for q in queue_names],
        "jobs": jobs,
        "failed": failures,
    }
