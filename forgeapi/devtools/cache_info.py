"""The cache: the driver, what is stored, and the calls the app made to it."""
import json
from datetime import timedelta
from typing import Any

from tortoise import timezone

from forgeapi.support import Time

from .bodies import clip
from .store import MAX_CACHE_OPS, cache_ops

SHOWN_KEYS = 200
_READS = ("get", "pull", "has", "missing", "remember")


def _stats() -> dict[str, Any]:
    reads = [op for op in cache_ops.all() if op.op in _READS and op.hit is not None]
    hits = sum(1 for op in reads if op.hit)
    return {"reads": len(reads), "hits": hits, "misses": len(reads) - hits,
            "hit_rate": round(100 * hits / len(reads)) if reads else None}


def _loads(raw: str | None) -> Any:
    try:
        return clip(json.loads(raw)) if raw is not None else None
    except ValueError:
        return clip(raw)


async def _database_keys() -> tuple[int, list[dict[str, Any]]]:
    from forgeapi.cache.models import CacheEntry

    now = timezone.now()            # the clock the database driver itself compares with
    total = await CacheEntry.all().count()
    rows = []
    for entry in await CacheEntry.all().order_by("key").limit(SHOWN_KEYS):
        at = entry.expires_at
        rows.append({"key": entry.key, "size": len(entry.value),
                     "expires": None if at is None else Time.format(at) + (" UTC" if at.tzinfo else ""),
                     "expires_in": None if at is None else Time.human(at, relative_to=now),
                     "expired": at is not None and at <= now, "value": _loads(entry.value)})
    return total, rows


async def _redis_keys(driver: Any, prefix: str) -> tuple[int, list[dict[str, Any]]]:
    client = driver._client
    now = timezone.now()
    keys: list[str] = []
    async for key in client.scan_iter(match=f"{prefix}*", count=200):
        keys.append(key)
        if len(keys) >= SHOWN_KEYS:
            break
    rows = []
    for key in sorted(keys):
        raw = await client.get(key)
        ttl = await client.ttl(key)                         # -1: no expiry
        rows.append({"key": key, "size": len(raw) if raw is not None else 0, "expires": None,
                     "expires_in": None if ttl < 0 else Time.human(now + timedelta(seconds=ttl), relative_to=now),
                     "expired": False, "value": _loads(raw)})
    return len(rows), rows


async def describe_cache() -> dict[str, Any]:
    """The driver and its settings, the keys it holds (a database table or Redis), hit rate and recent calls."""
    from forgeapi.cache import Cache, DatabaseDriver, RedisDriver

    driver = Cache._driver
    info = {
        "driver": type(driver).__name__ if driver is not None else "DatabaseDriver",
        "configured": driver is not None,
        "prefix": Cache._prefix, "ttl": Cache._default_ttl,
    }
    keys: list[dict[str, Any]] = []
    total = 0
    error: str | None = None
    try:
        if driver is None or isinstance(driver, DatabaseDriver):
            total, keys = await _database_keys()
        elif isinstance(driver, RedisDriver):
            total, keys = await _redis_keys(driver, Cache._prefix)
        else:
            error = f"Listing keys is not supported for {type(driver).__name__}."
    except Exception as exc:        # no table (the cache models are not in config/database.py) or Redis is down
        error = f"{type(exc).__name__}: {exc}"[:240]
    return {"info": info, "stats": _stats(), "keys": keys, "total": total, "keys_error": error,
            "ops": [{**vars(op)} for op in cache_ops.all()], "ops_limit": MAX_CACHE_OPS}
