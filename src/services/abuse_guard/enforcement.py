"""Request gate: a temporarily blocked API key gets HTTP 429 on inference routes.

Called from key authentication (``src/security/deps.py::get_api_key``) and,
for keys sent as ``x-api-key``, from the Anthropic Messages route. The 429 is
raised before the route runs, so a rejected request is not routed, not billed
and not recorded in ``chat_completion_requests``.

Only POSTs to the inference paths below are gated. Account, key management
and billing routes keep working for a blocked key.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from src.services.abuse_guard import blocks, settings

logger = logging.getLogger(__name__)

ERROR_CODE = "key_temporarily_blocked"
ERROR_TYPE = "key_temporarily_blocked"

INFERENCE_PATH_PREFIXES: tuple[str, ...] = (
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/messages",
    "/v1/responses",
    "/v1/embeddings",
    "/v1/images",
    "/v1/audio",
    "/v1/tools",
)


def is_inference_path(path: Any) -> bool:
    if not isinstance(path, str):
        return False
    path = path.rstrip("/") or "/"
    return any(path == p or path.startswith(p + "/") for p in INFERENCE_PATH_PREFIXES)


def blocked_error(expiry: float, now: float | None = None) -> HTTPException:
    """429 ``key_temporarily_blocked`` with ``Retry-After`` (seconds left)."""
    now = time.time() if now is None else now
    until = datetime.fromtimestamp(math.ceil(expiry), UTC)
    iso = until.isoformat(timespec="seconds").replace("+00:00", "Z")
    return HTTPException(
        status_code=429,
        detail={
            "error": {
                "type": ERROR_TYPE,
                "code": ERROR_CODE,
                "message": (
                    "This API key is temporarily blocked because of unusual request volume. "
                    f"It unblocks automatically at {iso}. Contact support if this is unexpected."
                ),
            }
        },
        headers={"Retry-After": str(max(1, math.ceil(expiry - now)))},
    )


def _gated_path(request: Any) -> str | None:
    """The request path when this request is a gated inference call, else None."""
    if request is None:
        return None
    try:
        if getattr(request, "method", None) != "POST":
            return None
        path = request.url.path
    except Exception:  # noqa: BLE001 - test doubles without a URL
        return None
    return path if is_inference_path(path) else None


async def enforce_key_not_blocked(user: dict[str, Any] | None, request: Any) -> None:
    """Raise the 429 when ``user``'s key (``key_id``) is temporarily blocked.

    Cheap for everyone else: no I/O when the answer is cached in this process
    (see ``blocks``). Any failure of the lookup lets the request through.
    """
    path = _gated_path(request)
    if path is None or not isinstance(user, dict):
        return
    key_id = user.get("key_id")
    if not isinstance(key_id, int) or isinstance(key_id, bool) or key_id <= 0:
        return
    try:
        if not settings.enabled():
            return
        expiry = blocks.cached(key_id)
        if expiry is blocks.MISS:
            expiry = await asyncio.to_thread(blocks.lookup, key_id)
    except Exception as e:  # noqa: BLE001 - a broken guard must not block traffic
        logger.warning("Abuse guard: block check failed (%s); allowing", type(e).__name__)
        return
    if expiry is None or expiry <= time.time():
        return
    blocks.note_rejection(key_id, path, expiry)
    raise blocked_error(expiry)


async def enforce_api_key_not_blocked(api_key: str | None, request: Any) -> None:
    """Same gate for a route that resolved the key string itself (``x-api-key``)."""
    if not api_key or _gated_path(request) is None:
        return
    try:
        if not settings.enabled():
            return
        from src.services.user_lookup_cache import get_user

        user = await asyncio.to_thread(get_user, api_key)
    except Exception as e:  # noqa: BLE001
        logger.warning("Abuse guard: key lookup failed (%s); allowing", type(e).__name__)
        return
    await enforce_key_not_blocked(user, request)
