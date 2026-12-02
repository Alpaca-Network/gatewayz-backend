"""Block lookup for the request gate, and the Redis side of a block.

A block lives in ``api_key_blocks`` (source of truth) and is mirrored to Redis
as ``abuse_block:<api_key_id>`` = expiry (epoch seconds) with a TTL of the
time left, written when the block is placed and re-written by every run of the
scheduled job.

Cost of a lookup, per key:

1. in-process cache, ``LOCAL_CACHE_SECONDS``: no I/O. Covers the answer
   "not blocked" too, so a normal key costs one Redis GET every few seconds.
2. Redis GET.
3. Redis unavailable: the database, at most once per key per
   ``DB_FALLBACK_SECONDS``.
4. Database unavailable too: the key is treated as not blocked (fail open)
   and a warning is logged.

A lift or a new block reaches other API replicas within
``LOCAL_CACHE_SECONDS`` (``DB_FALLBACK_SECONDS`` while Redis is down).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

REDIS_PREFIX = "abuse_block:"
LOCAL_CACHE_SECONDS = 5.0
DB_FALLBACK_SECONDS = 60.0
# After a Redis error, skip Redis for this long (a dead Redis costs a connect
# timeout per attempt).
REDIS_RETRY_SECONDS = 15.0
# A blocked key's rejections are logged at most once per key per this long.
REJECTION_LOG_SECONDS = 60.0
_MAX_ENTRIES = 50_000

MISS = object()

_lock = threading.Lock()
# key id -> (monotonic time cached, expiry epoch or None)
_local: dict[int, tuple[float, float | None]] = {}
_db_checked: dict[int, tuple[float, float | None]] = {}
# key id -> (monotonic time of the last log line, rejections since)
_rejections: dict[int, tuple[float, int]] = {}
_redis_down_until = 0.0


class RedisUnavailable(Exception):
    pass


def redis_key(api_key_id: int) -> str:
    return f"{REDIS_PREFIX}{int(api_key_id)}"


def reset_caches() -> None:
    """Forget everything cached in this process (tests)."""
    global _redis_down_until
    with _lock:
        _local.clear()
        _db_checked.clear()
        _rejections.clear()
        _redis_down_until = 0.0


def _redis():
    """The shared Redis client, or raise ``RedisUnavailable``."""
    from src.config.redis_config import get_redis_client, is_redis_available

    if not is_redis_available():
        raise RedisUnavailable("redis not available")
    client = get_redis_client()
    if client is None:
        raise RedisUnavailable("no redis client")
    return client


def _db_active_expiry(api_key_id: int) -> float | None:
    """Latest expiry (epoch) of the key's blocks in force, from the database."""
    from src.db import abuse_guard as db

    rows = db.active_blocks(api_key_id)
    expiries = [e for e in (to_epoch(row.get("expires_at")) for row in rows) if e is not None]
    return max(expiries) if expiries else None


def to_epoch(value: Any) -> float | None:
    """Epoch seconds from a datetime, an ISO string or a number; None if unreadable."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        number = float(text)
        return number if math.isfinite(number) else None
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def _remember(cache: dict[int, tuple[float, float | None]], key_id: int, expiry: float | None):
    with _lock:
        if len(cache) >= _MAX_ENTRIES:
            cache.clear()
        cache[key_id] = (time.monotonic(), expiry)


def cached(api_key_id: int) -> Any:
    """Expiry epoch, None (not blocked) or ``MISS`` -- from memory only."""
    entry = _local.get(api_key_id)
    if entry is None or time.monotonic() - entry[0] >= LOCAL_CACHE_SECONDS:
        return MISS
    return entry[1]


def _from_redis(api_key_id: int) -> float | None:
    global _redis_down_until
    if time.monotonic() < _redis_down_until:
        raise RedisUnavailable("redis recently failed")
    try:
        value = _redis().get(redis_key(api_key_id))
    except Exception as e:
        _redis_down_until = time.monotonic() + REDIS_RETRY_SECONDS
        raise RedisUnavailable(type(e).__name__) from e
    return to_epoch(value)


def _from_db(api_key_id: int) -> float | None:
    """Database fallback, at most once per key per ``DB_FALLBACK_SECONDS``."""
    entry = _db_checked.get(api_key_id)
    if entry is not None and time.monotonic() - entry[0] < DB_FALLBACK_SECONDS:
        return entry[1]
    try:
        expiry = _db_active_expiry(api_key_id)
    except Exception as e:  # noqa: BLE001 - a broken guard must not block traffic
        logger.warning(
            "Abuse guard: block lookup unavailable (Redis and database) for key id %s: %s; "
            "allowing the request",
            api_key_id,
            type(e).__name__,
        )
        expiry = None
    _remember(_db_checked, api_key_id, expiry)
    return expiry


def lookup(api_key_id: int) -> float | None:
    """Expiry epoch of the key's block, or None. Does I/O; never raises."""
    try:
        expiry = _from_redis(api_key_id)
    except RedisUnavailable:
        expiry = _from_db(api_key_id)
    _remember(_local, api_key_id, expiry)
    return expiry


def blocked_until(api_key_id: int) -> float | None:
    """Expiry epoch when the key is blocked right now, else None."""
    expiry = cached(api_key_id)
    if expiry is MISS:
        expiry = lookup(api_key_id)
    if expiry is not None and expiry > time.time():
        return expiry
    return None


def write_redis(api_key_id: int, expires_at: Any) -> bool:
    """Mirror a block to Redis with TTL = time left. True when written."""
    expiry = to_epoch(expires_at)
    if expiry is None:
        return False
    ttl = math.ceil(expiry - time.time())
    if ttl <= 0:
        return False
    # This replica enforces at once, whatever happens to Redis.
    _remember(_local, api_key_id, expiry)
    _remember(_db_checked, api_key_id, expiry)
    try:
        _redis().set(redis_key(api_key_id), repr(expiry), ex=ttl)
        return True
    except Exception as e:  # noqa: BLE001 - the database row still holds the block
        logger.warning(
            "Abuse guard: could not write the block for key id %s to Redis: %s",
            api_key_id,
            type(e).__name__,
        )
        return False


def clear_redis(api_key_id: int) -> bool:
    """Remove a block from Redis and from this process. True when Redis was reached."""
    _remember(_local, api_key_id, None)
    _remember(_db_checked, api_key_id, None)
    try:
        _redis().delete(redis_key(api_key_id))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "Abuse guard: could not remove the block for key id %s from Redis: %s",
            api_key_id,
            type(e).__name__,
        )
        return False


def note_rejection(api_key_id: int, path: str, expiry: float) -> bool:
    """Log a rejected request, at most once per key per ``REJECTION_LOG_SECONDS``.

    Rejections write nothing to the database: a row per rejected request would
    keep the key's failure count high and the block would feed itself. Returns
    True when a line was logged.
    """
    now = time.monotonic()
    with _lock:
        last, count = _rejections.get(api_key_id, (None, 0))
        if last is not None and now - last < REJECTION_LOG_SECONDS:
            _rejections[api_key_id] = (last, count + 1)
            return False
        if len(_rejections) >= _MAX_ENTRIES:
            _rejections.clear()
        _rejections[api_key_id] = (now, 0)
    logger.warning(
        "ABUSE_GUARD_BLOCKED_REQUEST key_id=%s path=%s blocked_until=%s "
        "rejected_since_last_line=%s",
        api_key_id,
        path,
        datetime.fromtimestamp(expiry, UTC).isoformat(timespec="seconds"),
        count + 1,
    )
    return True
