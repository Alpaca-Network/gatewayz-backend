"""In-process emergency stop: refuse to use Gatewayz's own key for a provider.

The source of truth is ``spend_guard_provider_stops`` (active rows). Each
replica keeps the set of stopped providers in memory so the request path never
touches the database: the spend guard scheduler reloads it every
``REFRESH_SECONDS`` (``refresh_from_db``), and the kill switch / admin clear
update it immediately on the replica that acted.

``ensure_provider_enabled(slug)`` is called where a provider client is about to
use the platform key (BYOK requests use the customer's key and are not
blocked). It raises ``ProviderDisabledError``, an HTTP 503 with error type
``provider_disabled``; 503 is a failover status, so the chat routes move on to
the next provider in the chain and only fail when none is left.

A failed reload keeps the last known set (a stop is never dropped because the
database is unreachable).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 30
ERROR_TYPE = "provider_disabled"

_lock = threading.Lock()
_stopped: dict[str, dict[str, Any]] = {}
_last_refresh: datetime | None = None
_last_refresh_error: str | None = None


class ProviderDisabledError(HTTPException):
    """503: the spend guard emergency stop is active for this provider."""

    def __init__(self, provider: str):
        self.provider = provider
        super().__init__(
            status_code=503,
            detail={
                "error": {
                    "message": (
                        f"Provider '{provider}' is temporarily disabled by Gatewayz. "
                        "Try another model or provider."
                    ),
                    "type": ERROR_TYPE,
                    "code": ERROR_TYPE,
                    "provider": provider,
                }
            },
        )


def is_provider_stopped(provider: str) -> bool:
    return provider in _stopped


def ensure_provider_enabled(provider: str) -> None:
    """Raise ``ProviderDisabledError`` when the emergency stop is on for ``provider``."""
    if provider in _stopped:
        raise ProviderDisabledError(provider)


def mark_stopped(provider: str, info: dict[str, Any] | None = None) -> None:
    with _lock:
        _stopped[provider] = dict(info or {})
    logger.error("Spend guard: emergency stop ACTIVE for provider %s", provider)


def mark_cleared(provider: str) -> None:
    with _lock:
        _stopped.pop(provider, None)
    logger.warning("Spend guard: emergency stop cleared for provider %s", provider)


def _load_active() -> list[dict[str, Any]]:
    from src.db.spend_guard import list_provider_stops

    return list_provider_stops(active_only=True)


def refresh_from_db(load_fn: Callable[[], list[dict[str, Any]]] | None = None) -> bool:
    """Replace the in-memory set with the active rows. False (set kept) on failure."""
    global _last_refresh, _last_refresh_error

    try:
        rows = load_fn() if load_fn is not None else _load_active()
    except Exception as e:  # noqa: BLE001 - keep the last known stops
        _last_refresh_error = type(e).__name__
        logger.warning("Spend guard: provider stop reload failed: %s", type(e).__name__)
        return False
    fresh = {
        str(row["provider"]): {
            "trigger_kind": row.get("trigger_kind"),
            "engaged_at": row.get("engaged_at"),
        }
        for row in rows
        if row.get("provider") and row.get("active", True)
    }
    with _lock:
        added = set(fresh) - set(_stopped)
        removed = set(_stopped) - set(fresh)
        _stopped.clear()
        _stopped.update(fresh)
    _last_refresh = datetime.now(UTC)
    _last_refresh_error = None
    for provider in sorted(added):
        logger.error("Spend guard: emergency stop ACTIVE for provider %s", provider)
    for provider in sorted(removed):
        logger.warning("Spend guard: emergency stop cleared for provider %s", provider)
    return True


def snapshot() -> dict[str, Any]:
    """This replica's view (for GET /admin/spend-guard)."""
    return {
        "stopped_providers": sorted(_stopped),
        "last_refresh": _last_refresh.isoformat() if _last_refresh else None,
        "last_refresh_error": _last_refresh_error,
    }


def _reset_for_tests() -> None:
    global _last_refresh, _last_refresh_error
    with _lock:
        _stopped.clear()
    _last_refresh = None
    _last_refresh_error = None
